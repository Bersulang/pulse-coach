import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, event, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import (
    ActivePlan,
    AsyncJob,
    EventIdempotencyLog,
    FeishuWorkbook,
    UserProfileModel,
)

logger = logging.getLogger(__name__)

JobHandler = Callable[[AsyncSession, dict[str, Any]], Awaitable[None]]

# 模块级唤醒事件：业务事务 commit 后立即唤醒空闲睡眠中的 OutboxWorker（避免无谓轮询）
_wakeup_event: asyncio.Event | None = None
_wakeup_loop: asyncio.AbstractEventLoop | None = None


def get_outbox_wakeup_event() -> asyncio.Event:
    """获取绑定到当前运行事件循环的模块级 Outbox 唤醒事件。"""
    global _wakeup_event, _wakeup_loop
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if _wakeup_event is None or (current_loop is not None and _wakeup_loop is not current_loop):
        _wakeup_event = asyncio.Event()
        _wakeup_loop = current_loop
    return _wakeup_event


def notify_outbox_wakeup() -> None:
    """触发 OutboxWorker 立即唤醒（由事务 after_commit 监听调用）。"""
    if _wakeup_event is not None:
        _wakeup_event.set()


_URL_CRED_RE = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|app[_-]?secret|secret|token|password|passwd|authorization)"
    r"(\s*[:=]\s*['\"]?)([^\s,'\";&}]+)"
)
_PREFIX_SECRET_RE = re.compile(r"\b(sk|wh)_[A-Za-z0-9_\-]{6,}")


def sanitize_outbox_error(exc: Exception, *, max_len: int = 240) -> str:
    """脱敏并截断 Outbox 任务错误信息，防止数据库密码、Bearer Token 或 API Key 落入 last_error。"""
    raw = f"{type(exc).__name__}: {exc}"
    cleaned = _URL_CRED_RE.sub("://***:***@", raw)
    cleaned = _BEARER_RE.sub("Bearer ***", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2***", cleaned)
    cleaned = _PREFIX_SECRET_RE.sub(r"\1_***", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


async def enqueue_projection(
    session: AsyncSession,
    *,
    job_type: str,
    entity_ref: dict[str, Any],
    dedupe_key: str,
) -> None:
    """在调用方业务事务内写入 Outbox 投影任务（dedupe_key 冲突时重置为 pending 合并变更）。"""
    now = datetime.now(UTC)
    stmt = (
        pg_insert(AsyncJob)
        .values(
            job_id=f"job_{uuid4().hex[:12]}",
            job_type=job_type,
            dedupe_key=dedupe_key,
            payload=entity_ref,
            status="pending",
            attempts=0,
            run_after=now,
            locked_at=None,
            last_error=None,
        )
        .on_conflict_do_update(
            index_elements=[AsyncJob.dedupe_key],
            set_={
                "job_type": job_type,
                "payload": entity_ref,
                "status": "pending",
                "attempts": 0,
                "run_after": now,
                "locked_at": None,
                "last_error": None,
            },
        )
    )
    await session.execute(stmt)

    # 在同一业务 session 上注册一次性 after_commit 钩子：仅提交时唤醒 Worker，回滚不唤醒
    sync_session = session.sync_session
    sync_session.info["_outbox_pending_wakeup"] = True
    if not sync_session.info.get("_outbox_wakeup_registered"):
        sync_session.info["_outbox_wakeup_registered"] = True

        def _on_after_commit(sess: Any) -> None:
            sess.info.pop("_outbox_wakeup_registered", None)
            if sess.info.pop("_outbox_pending_wakeup", False):
                notify_outbox_wakeup()

        def _on_after_rollback(sess: Any) -> None:
            sess.info.pop("_outbox_pending_wakeup", None)

        event.listen(sync_session, "after_commit", _on_after_commit, once=True)
        event.listen(sync_session, "after_rollback", _on_after_rollback, once=True)


def _resolve_user_local_date_str(tz_name: str, now_utc: datetime) -> str:
    key = (tz_name or "").strip() or "Asia/Shanghai"
    try:
        tz = ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        tz = ZoneInfo("Asia/Shanghai")
    return now_utc.astimezone(tz).date().isoformat()


class OutboxWorker:
    """进程内 Outbox Worker：PG FOR UPDATE SKIP LOCKED 领取、指数退避与日级调度。"""

    def __init__(
        self,
        *,
        handlers: dict[str, JobHandler] | None = None,
        max_idle_seconds: float | None = None,
        daily_check_interval_seconds: float | None = None,
        lock_timeout_seconds: int | None = None,
        max_attempts: int | None = None,
        base_backoff_seconds: int = 30,
        enable_daily_scheduler: bool = True,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._handlers: dict[str, JobHandler] = dict(handlers or {})
        self.max_idle_seconds = (
            max_idle_seconds
            if max_idle_seconds is not None
            else float(settings.outbox_max_idle_seconds)
        )
        self.daily_check_interval_seconds = (
            daily_check_interval_seconds
            if daily_check_interval_seconds is not None
            else float(settings.outbox_daily_check_interval_seconds)
        )
        self.lock_timeout_seconds = (
            lock_timeout_seconds
            if lock_timeout_seconds is not None
            else settings.outbox_lock_timeout_seconds
        )
        self.max_attempts = (
            max_attempts if max_attempts is not None else settings.outbox_max_attempts
        )
        self.base_backoff_seconds = base_backoff_seconds
        self.enable_daily_scheduler = enable_daily_scheduler
        self._clock = clock or (lambda: datetime.now(UTC))
        self._last_daily_check_at: datetime | None = None
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def register_handler(self, job_type: str, handler: JobHandler) -> None:
        """注册投影任务处理器（便于 M2b 零改动扩展日历/置顶等新投影目标）。"""
        self._handlers[job_type] = handler

    async def claim_next_job(
        self,
        session: AsyncSession,
        *,
        now: datetime | None = None,
    ) -> AsyncJob | None:
        """原子领取一条待执行或锁超时的 Outbox 任务并置为 running。"""
        current = now or datetime.now(UTC)
        stale_before = current - timedelta(seconds=self.lock_timeout_seconds)

        stmt = (
            select(AsyncJob)
            .where(
                or_(
                    and_(AsyncJob.status == "pending", AsyncJob.run_after <= current),
                    and_(
                        AsyncJob.status == "running",
                        AsyncJob.locked_at.is_not(None),
                        AsyncJob.locked_at <= stale_before,
                    ),
                )
            )
            .order_by(AsyncJob.run_after.asc(), AsyncJob.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        job = (await session.execute(stmt)).scalar_one_or_none()
        if job is None:
            return None

        job.status = "running"
        job.locked_at = current
        await session.flush()
        return job

    async def process_one(self, *, now: datetime | None = None) -> bool:
        """领取并执行单条任务；无可执行任务返回 False。"""
        current = now or datetime.now(UTC)
        async with AsyncSessionLocal() as claim_session:
            job = await self.claim_next_job(claim_session, now=current)
            if job is None:
                return False
            job_id = job.job_id
            job_type = job.job_type
            payload = dict(job.payload or {})
            prev_attempts = job.attempts
            await claim_session.commit()

        handler = self._handlers.get(job_type)
        if handler is None:
            err_msg = f"未注册的 Outbox 任务类型: {job_type}"
            logger.error("Outbox 任务失败（未注册处理器）: job_id=%s type=%s", job_id, job_type)
            async with AsyncSessionLocal() as fail_session:
                await fail_session.execute(
                    update(AsyncJob)
                    .where(AsyncJob.job_id == job_id)
                    .values(status="failed", locked_at=None, last_error=err_msg)
                )
                await fail_session.commit()
            return True

        try:
            async with AsyncSessionLocal() as exec_session:
                await handler(exec_session, payload)
                await exec_session.commit()
        except Exception as exc:
            next_attempts = prev_attempts + 1
            sanitized = sanitize_outbox_error(exc)
            if next_attempts >= self.max_attempts:
                logger.error(
                    "Outbox 任务重试耗尽并置为 failed: job_id=%s type=%s attempts=%d err=%s",
                    job_id,
                    job_type,
                    next_attempts,
                    sanitized,
                )
                async with AsyncSessionLocal() as fail_session:
                    await fail_session.execute(
                        update(AsyncJob)
                        .where(AsyncJob.job_id == job_id)
                        .values(
                            status="failed",
                            attempts=next_attempts,
                            locked_at=None,
                            last_error=sanitized,
                        )
                    )
                    await fail_session.commit()
            else:
                backoff_secs = min(3600, self.base_backoff_seconds * (2 ** (next_attempts - 1)))
                next_run_after = current + timedelta(seconds=backoff_secs)
                logger.warning(
                    "Outbox 任务执行失败，%ds 后第 %d/%d 次重试: job_id=%s type=%s err=%s",
                    backoff_secs,
                    next_attempts,
                    self.max_attempts,
                    job_id,
                    job_type,
                    sanitized,
                )
                async with AsyncSessionLocal() as retry_session:
                    await retry_session.execute(
                        update(AsyncJob)
                        .where(AsyncJob.job_id == job_id)
                        .values(
                            status="pending",
                            attempts=next_attempts,
                            run_after=next_run_after,
                            locked_at=None,
                            last_error=sanitized,
                        )
                    )
                    await retry_session.commit()
            return True

        async with AsyncSessionLocal() as done_session:
            # 仅在仍为 running 时置 done（防止执行期间同 dedupe_key 又有新变更被重置为 pending）
            await done_session.execute(
                update(AsyncJob)
                .where(AsyncJob.job_id == job_id, AsyncJob.status == "running")
                .values(status="done", locked_at=None, last_error=None)
            )
            await done_session.commit()
        return True

    async def enqueue_daily_workbook_jobs(self, *, now_utc: datetime | None = None) -> int:
        """进程内轻量日级调度：按用户本地时区每天入队一次 14 天课表滚动与滚动清理任务。"""
        current = now_utc or datetime.now(UTC)
        enqueued = 0

        async with AsyncSessionLocal() as session:
            plan_users = set(
                (
                    await session.execute(
                        select(ActivePlan.user_id).where(
                            ActivePlan.status == "active",
                            ActivePlan.user_id.like("feishu_%"),
                        )
                    )
                )
                .scalars()
                .all()
            )
            wb_users = set(
                (
                    await session.execute(
                        select(FeishuWorkbook.user_id).where(
                            FeishuWorkbook.user_id.like("feishu_%")
                        )
                    )
                )
                .scalars()
                .all()
            )
            target_users = sorted(plan_users | wb_users)
            if not target_users:
                return 0

            profiles = {
                row.user_id: row.timezone
                for row in (
                    await session.execute(
                        select(UserProfileModel).where(UserProfileModel.user_id.in_(target_users))
                    )
                )
                .scalars()
                .all()
            }

            for user_id in target_users:
                local_date_str = _resolve_user_local_date_str(
                    profiles.get(user_id, "Asia/Shanghai"),
                    current,
                )

                # 1. 每日 14 天训练日志滚动窗口同步
                if user_id in plan_users and "workbook_sync_plan" in self._handlers:
                    sync_claim = (
                        pg_insert(EventIdempotencyLog)
                        .values(
                            idempotency_key=f"outbox_daily_sync:{user_id}:{local_date_str}",
                            event_type="outbox_daily_sync",
                            response_snapshot={"local_date": local_date_str},
                        )
                        .on_conflict_do_nothing(
                            index_elements=[EventIdempotencyLog.idempotency_key]
                        )
                        .returning(EventIdempotencyLog.idempotency_key)
                    )
                    if (await session.execute(sync_claim)).scalar_one_or_none() is not None:
                        await enqueue_projection(
                            session,
                            job_type="workbook_sync_plan",
                            entity_ref={
                                "user_id": user_id,
                                "entity_type": "active_plan",
                                "entity_id": "daily_roll",
                            },
                            dedupe_key=f"workbook_sync_plan:{user_id}",
                        )
                        enqueued += 1

                # 2. 每日滚动清理（12 个月 / 6 个月 / 1900 行预警）
                if user_id in wb_users and "workbook_prune" in self._handlers:
                    prune_claim = (
                        pg_insert(EventIdempotencyLog)
                        .values(
                            idempotency_key=f"outbox_daily_prune:{user_id}:{local_date_str}",
                            event_type="outbox_daily_prune",
                            response_snapshot={"local_date": local_date_str},
                        )
                        .on_conflict_do_nothing(
                            index_elements=[EventIdempotencyLog.idempotency_key]
                        )
                        .returning(EventIdempotencyLog.idempotency_key)
                    )
                    if (await session.execute(prune_claim)).scalar_one_or_none() is not None:
                        await enqueue_projection(
                            session,
                            job_type="workbook_prune",
                            entity_ref={
                                "user_id": user_id,
                                "entity_type": "workbook",
                                "entity_id": local_date_str,
                            },
                            dedupe_key=f"workbook_prune:{user_id}",
                        )
                        enqueued += 1

            await session.commit()
        return enqueued

    async def _next_pending_run_after(self) -> datetime | None:
        """查询最早一条待执行 pending 任务的 run_after，用于计算按需睡眠时长。"""
        async with AsyncSessionLocal() as session:
            stmt = select(func.min(AsyncJob.run_after)).where(AsyncJob.status == "pending")
            return (await session.execute(stmt)).scalar_one_or_none()

    async def compute_idle_sleep_seconds(self, *, now: datetime | None = None) -> float:
        """计算按需睡眠时长：取下一个 pending 任务、下一次日级调度与 max_idle_seconds 的最小值。"""
        current = now or self._clock()
        candidates: list[float] = [max(0.05, float(self.max_idle_seconds))]

        if self.enable_daily_scheduler and self._last_daily_check_at is not None:
            next_daily = self._last_daily_check_at + timedelta(
                seconds=self.daily_check_interval_seconds
            )
            candidates.append(max(0.05, (next_daily - current).total_seconds()))

        next_run_after = await self._next_pending_run_after()
        if next_run_after is not None:
            candidates.append(max(0.05, (next_run_after - current).total_seconds()))

        return min(candidates)

    async def _wait_for_wakeup_or_timeout(self, timeout_seconds: float) -> None:
        wakeup = get_outbox_wakeup_event()
        if self._stop_event.is_set() or wakeup.is_set():
            return
        stop_task = asyncio.create_task(self._stop_event.wait())
        wake_task = asyncio.create_task(wakeup.wait())
        try:
            _, pending = await asyncio.wait(
                {stop_task, wake_task},
                timeout=max(0.05, timeout_seconds),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            stop_task.cancel()
            wake_task.cancel()
            raise

    async def _run_loop(self) -> None:
        wakeup = get_outbox_wakeup_event()
        while not self._stop_event.is_set():
            # 在排空队列前先清零唤醒事件，防止处理结束与进入睡眠之间发生丢失唤醒
            wakeup.clear()
            try:
                now = self._clock()
                if self.enable_daily_scheduler and (
                    self._last_daily_check_at is None
                    or (now - self._last_daily_check_at).total_seconds()
                    >= self.daily_check_interval_seconds
                ):
                    await self.enqueue_daily_workbook_jobs(now_utc=now)
                    self._last_daily_check_at = now

                while not self._stop_event.is_set():
                    processed = await self.process_one(now=self._clock())
                    if not processed:
                        break
            except Exception:
                logger.exception("Outbox Worker 轮询周期发生异常")

            if self._stop_event.is_set() or wakeup.is_set():
                continue

            try:
                sleep_secs = await self.compute_idle_sleep_seconds(now=self._clock())
            except Exception:
                logger.exception("计算 Outbox 空闲睡眠时长失败，回退至 max_idle_seconds")
                sleep_secs = max(0.05, float(self.max_idle_seconds))

            await self._wait_for_wakeup_or_timeout(sleep_secs)

    def start(self) -> asyncio.Task[None]:
        """启动后台轮询协程。"""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="outbox-worker")
        return self._task

    async def stop(self) -> None:
        """优雅停止 Worker：等待当前任务处理收尾，未执行任务保留在 PG 中不丢失。"""
        self._stop_event.set()
        if self._task is not None:
            try:
                await self._task
            finally:
                self._task = None
