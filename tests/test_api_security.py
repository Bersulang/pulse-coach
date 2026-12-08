import json
from uuid import uuid4

import httpx
from sqlalchemy import delete

from app.common.security import hash_webhook_token, issue_access_token, verify_webhook_token
from app.core.database import AsyncSessionLocal
from app.core.models import User
from app.routers.plans import _live_streams


async def test_auth_ssrf_and_byok_guardrails(api_client: httpx.AsyncClient) -> None:
    # 1. 健康检查
    health = await api_client.get("/")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    # 2. 未携带凭证拦截 401 / 1002
    unauth = await api_client.post("/api/v1/plans/generate", json={"message": "hi"})
    assert unauth.status_code == 401
    assert unauth.json()["code"] == 1002

    # 3. 篡改 Token 拦截 401 / 1002
    bad_tok = await api_client.post(
        "/api/v1/plans/generate",
        json={"message": "hi"},
        headers={"Authorization": "Bearer fake.token"},
    )
    assert bad_tok.status_code == 401
    assert bad_tok.json()["code"] == 1002

    valid_token = issue_access_token("user_42")

    # 4. BYOK 缺参三元联动拦截 400 / 2002
    partial_byok = await api_client.post(
        "/api/v1/plans/generate",
        json={"message": "hi"},
        headers={
            "Authorization": f"Bearer {valid_token}",
            "X-LLM-API-Key": "sk-only",
        },
    )
    assert partial_byok.status_code == 400
    assert partial_byok.json()["code"] == 2002

    # 5. BYOK SSRF（云元数据地址 / 非白名单域名）拦截 400 / 2003
    ssrf = await api_client.post(
        "/api/v1/plans/generate",
        json={"message": "hi"},
        headers={
            "Authorization": f"Bearer {valid_token}",
            "X-LLM-API-Key": "sk-test",
            "X-LLM-Base-URL": "https://169.254.169.254/v1",
            "X-LLM-Model": "gpt-4o",
        },
    )
    assert ssrf.status_code == 400
    assert ssrf.json()["code"] == 2003


async def test_pg_persistence_restart_recovery_anti_idor_and_optimistic_lock(
    api_client: httpx.AsyncClient,
) -> None:
    session_key = f"it_{uuid4().hex[:8]}"
    owner_uid = f"sbx_{session_key}"
    sbx_owner = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": session_key}
    sbx_other = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": f"other_{uuid4().hex[:6]}"}

    try:
        # 1. 发起沙盒 SSE 编排流（真实写入 Postgres Checkpointer 与 thread_runs 表）
        resp = await api_client.post(
            "/api/v1/plans/generate",
            json={"message": "男28岁，膝盖痛，家里有哑铃，想减脂，确认无高危病史"},
            headers=sbx_owner,
        )
        assert resp.status_code == 200
        thread_id = resp.headers["x-thread-id"]

        event_types = [
            json.loads(line.removeprefix("data: "))["type"]
            for line in resp.text.splitlines()
            if line.startswith("data: ")
        ]
        assert "validation_retry" in event_types
        assert "hitl_interrupt" in event_types
        assert event_types[-1] == "done"

        # 2. 模拟后端进程重启：清空全部内存广播通道，验证后续全部从 PostgreSQL 零丢失恢复
        _live_streams.clear()

        # 3. 防 IDOR：其他会话禁止访问该 thread 快照（403 / 1003）
        forbidden = await api_client.get(
            f"/api/v1/agent/threads/{thread_id}/state", headers=sbx_other
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == 1003

        # 4. 本人从 PostgreSQL 恢复挂起快照
        snap = await api_client.get(f"/api/v1/agent/threads/{thread_id}/state", headers=sbx_owner)
        assert snap.status_code == 200
        data = snap.json()
        assert data["status"] == "awaiting_approval"
        assert data["plan_version"] == 0
        assert data["diet_plan"]["actual_calories"] > 0

        # 5. 乐观锁冲突拦截（409 / 1009）
        conflict = await api_client.post(
            f"/api/v1/agent/threads/{thread_id}/approve",
            json={"approved": True, "expected_version": 99},
            headers=sbx_owner,
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == 1009

        # 6. 正确版本号审批恢复并原子写入 active_plans SSOT 表
        approved = await api_client.post(
            f"/api/v1/agent/threads/{thread_id}/approve",
            json={"approved": True, "expected_version": 0},
            headers=sbx_owner,
        )
        assert approved.status_code == 200
        approved_data = approved.json()
        assert approved_data["approved"] is True
        assert approved_data["plan_version"] == 1
        assert approved_data["plan_id"].startswith("pln_")

        # 7. 直接读取 PostgreSQL SSOT 生效计划接口（日历工作台数据源）
        active = await api_client.get("/api/v1/plans/active", headers=sbx_owner)
        assert active.status_code == 200
        active_data = active.json()
        assert active_data["plan_id"] == approved_data["plan_id"]
        assert active_data["plan_version"] == 1
        assert active_data["workout_plan"]["citations"]
        assert active_data["diet_plan"]["actual_calories"] > 0
    finally:
        # 清理集成测试产生的临时用户（级联清理 active_plans / user_profiles / thread_runs）
        async with AsyncSessionLocal() as session:
            await session.execute(delete(User).where(User.id == owner_uid))
            await session.commit()


def test_webhook_token_hash_verification() -> None:
    digest = hash_webhook_token("wh_secret_abc")
    assert digest != "wh_secret_abc"
    assert verify_webhook_token("wh_secret_abc", digest)
    assert not verify_webhook_token("wh_secret_wrong", digest)
