import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from uuid import UUID, uuid5

logger = logging.getLogger(__name__)

# 飞书多维表格批量接口单次记录数硬上限
MAX_BITABLE_BATCH_SIZE = 500

_CLIENT_TOKEN_NAMESPACE = UUID("6f1c2a4e-3b7d-4c8e-9a5f-1d2e3f4a5b6c")


def deterministic_uuid4(seed: str) -> str:
    """由种子确定性地生成 UUIDv4 格式的字符串。

    飞书多维表格批量新增接口要求 client_token 必须是 UUIDv4 格式（否则报 1254037），
    而幂等重试又要求同一批数据每次得到相同的 token：先用 uuid5 做确定性哈希，
    再按 RFC 4122 设置 version=4 与 variant 位，得到合法且可复现的 v4 字符串。
    """
    return str(UUID(bytes=uuid5(_CLIENT_TOKEN_NAMESPACE, seed).bytes, version=4))

# 飞书多维表格字段类型枚举
BITABLE_FIELD_TEXT = 1
BITABLE_FIELD_NUMBER = 2
BITABLE_FIELD_SINGLE_SELECT = 3
BITABLE_FIELD_DATE = 5


@dataclass(frozen=True)
class BitableAppInfo:
    """多维表格应用元信息。"""

    app_token: str
    url: str
    # 创建多维表格时飞书会自动附带一张默认数据表（含 10 行空白记录），需在初始化后清理
    default_table_id: str = ""


@dataclass(frozen=True)
class BitableFieldSpec:
    """声明式字段规格：owner 为同步时判断列归属的唯一依据。"""

    name: str
    field_type: int
    owner: Literal["backend", "user"]
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class BitableViewSpec:
    """声明式视图规格。"""

    key: str
    name: str
    view_type: str = "grid"
    filter_today_field: str | None = None
    group_by_field: str | None = None


@dataclass(frozen=True)
class BitableRecord:
    """多维表格单行记录。"""

    record_id: str
    fields: dict[str, Any] = field(default_factory=dict)


class BitableClient(Protocol):
    """飞书多维表格客户端抽象协议（真实实现基于 lark-oapi，测试使用内存 fake）。"""

    async def create_app(
        self,
        name: str,
        *,
        time_zone: str = "Asia/Shanghai",
    ) -> BitableAppInfo: ...

    async def create_table(
        self,
        app_token: str,
        name: str,
        fields: list[BitableFieldSpec],
        *,
        default_view_name: str = "全部记录",
    ) -> str: ...

    async def create_view(
        self,
        app_token: str,
        table_id: str,
        view: BitableViewSpec,
    ) -> str: ...

    async def add_collaborator(
        self,
        app_token: str,
        open_id: str,
        *,
        perm: str = "full_access",
    ) -> None: ...

    async def batch_create_records(
        self,
        app_token: str,
        table_id: str,
        records: list[dict[str, Any]],
        *,
        client_token: str | None = None,
    ) -> list[str]: ...

    async def batch_update_records(
        self,
        app_token: str,
        table_id: str,
        records: list[BitableRecord],
    ) -> None: ...

    async def batch_delete_records(
        self,
        app_token: str,
        table_id: str,
        record_ids: list[str],
    ) -> None: ...

    async def list_records(
        self,
        app_token: str,
        table_id: str,
        *,
        filter_expr: str | None = None,
    ) -> list[BitableRecord]: ...

    async def delete_table(self, app_token: str, table_id: str) -> None: ...


def iter_batches[T](items: list[T], batch_size: int = MAX_BITABLE_BATCH_SIZE) -> list[list[T]]:
    """按飞书 500 条硬上限切分批量请求。"""
    if not items:
        return []
    size = max(1, min(batch_size, MAX_BITABLE_BATCH_SIZE))
    return [items[i : i + size] for i in range(0, len(items), size)]


class FeishuBitableClient:
    """基于 lark-oapi（bitable.v1 + drive.v1）的真实多维表格客户端（应用身份）。"""

    def __init__(self, app_id: str, app_secret: str) -> None:
        import lark_oapi as lark

        self._client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    def _create_app_sync(self, name: str, time_zone: str) -> BitableAppInfo:
        from lark_oapi.api.bitable.v1 import CreateAppRequest, ReqApp

        request = (
            CreateAppRequest.builder()
            .request_body(ReqApp.builder().name(name).time_zone(time_zone).build())
            .build()
        )
        response = self._client.bitable.v1.app.create(request)
        if not response.success() or response.data is None or response.data.app is None:
            raise RuntimeError(f"创建多维表格失败: code={response.code} msg={response.msg}")
        app_obj = response.data.app
        return BitableAppInfo(
            app_token=str(app_obj.app_token or ""),
            url=str(app_obj.url or ""),
            default_table_id=str(getattr(app_obj, "default_table_id", None) or ""),
        )

    def _create_table_sync(
        self,
        app_token: str,
        name: str,
        fields: list[BitableFieldSpec],
        default_view_name: str,
    ) -> str:
        from lark_oapi.api.bitable.v1 import (
            AppTableCreateHeader,
            AppTableFieldProperty,
            AppTableFieldPropertyOption,
            CreateAppTableRequest,
            CreateAppTableRequestBody,
            ReqTable,
        )

        headers: list[AppTableCreateHeader] = []
        for spec in fields:
            hdr_builder = AppTableCreateHeader.builder().field_name(spec.name).type(spec.field_type)
            if spec.options:
                opts = [AppTableFieldPropertyOption.builder().name(o).build() for o in spec.options]
                hdr_builder = hdr_builder.property(
                    AppTableFieldProperty.builder().options(opts).build()
                )
            headers.append(hdr_builder.build())

        request = (
            CreateAppTableRequest.builder()
            .app_token(app_token)
            .request_body(
                CreateAppTableRequestBody.builder()
                .table(
                    ReqTable.builder()
                    .name(name)
                    .default_view_name(default_view_name)
                    .fields(headers)
                    .build()
                )
                .build()
            )
            .build()
        )
        response = self._client.bitable.v1.app_table.create(request)
        if not response.success() or response.data is None or not response.data.table_id:
            raise RuntimeError(
                f"创建多维表格数据表失败({name}): code={response.code} msg={response.msg}"
            )
        return str(response.data.table_id)

    def _create_view_sync(
        self,
        app_token: str,
        table_id: str,
        view: BitableViewSpec,
    ) -> str:
        from lark_oapi.api.bitable.v1 import CreateAppTableViewRequest, ReqView

        request = (
            CreateAppTableViewRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .request_body(ReqView.builder().view_name(view.name).view_type(view.view_type).build())
            .build()
        )
        response = self._client.bitable.v1.app_table_view.create(request)
        if not response.success() or response.data is None or response.data.view is None:
            raise RuntimeError(
                f"创建多维表格视图失败({view.name}): code={response.code} msg={response.msg}"
            )
        return str(response.data.view.view_id or "")

    def _add_collaborator_sync(self, app_token: str, open_id: str, perm: str) -> None:
        from lark_oapi.api.drive.v1 import BaseMember, CreatePermissionMemberRequest

        request = (
            CreatePermissionMemberRequest.builder()
            .token(app_token)
            .type("bitable")
            .need_notification(False)
            .request_body(
                BaseMember.builder()
                .member_type("openid")
                .member_id(open_id)
                .perm(perm)
                .type("user")
                .build()
            )
            .build()
        )
        response = self._client.drive.v1.permission_member.create(request)
        if not response.success():
            raise RuntimeError(f"添加多维表格协作者失败: code={response.code} msg={response.msg}")

    def _batch_create_sync(
        self,
        app_token: str,
        table_id: str,
        batch: list[dict[str, Any]],
        client_token: str | None = None,
    ) -> list[str]:
        from lark_oapi.api.bitable.v1 import (
            AppTableRecord,
            BatchCreateAppTableRecordRequest,
            BatchCreateAppTableRecordRequestBody,
        )

        record_objs = [AppTableRecord.builder().fields(f).build() for f in batch]
        req_builder = (
            BatchCreateAppTableRecordRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .request_body(
                BatchCreateAppTableRecordRequestBody.builder().records(record_objs).build()
            )
        )
        if client_token:
            req_builder = req_builder.client_token(client_token)
        response = self._client.bitable.v1.app_table_record.batch_create(req_builder.build())
        if not response.success() or response.data is None:
            raise RuntimeError(f"批量新增多维表格记录失败: code={response.code} msg={response.msg}")
        created = response.data.records or []
        return [str(r.record_id or "") for r in created]

    def _batch_update_sync(
        self,
        app_token: str,
        table_id: str,
        batch: list[BitableRecord],
    ) -> None:
        from lark_oapi.api.bitable.v1 import (
            AppTableRecord,
            BatchUpdateAppTableRecordRequest,
            BatchUpdateAppTableRecordRequestBody,
        )

        record_objs = [
            AppTableRecord.builder().record_id(r.record_id).fields(r.fields).build() for r in batch
        ]
        request = (
            BatchUpdateAppTableRecordRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .request_body(
                BatchUpdateAppTableRecordRequestBody.builder().records(record_objs).build()
            )
            .build()
        )
        response = self._client.bitable.v1.app_table_record.batch_update(request)
        if not response.success():
            raise RuntimeError(f"批量更新多维表格记录失败: code={response.code} msg={response.msg}")

    def _batch_delete_sync(
        self,
        app_token: str,
        table_id: str,
        batch: list[str],
    ) -> None:
        from lark_oapi.api.bitable.v1 import (
            BatchDeleteAppTableRecordRequest,
            BatchDeleteAppTableRecordRequestBody,
        )

        request = (
            BatchDeleteAppTableRecordRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .request_body(BatchDeleteAppTableRecordRequestBody.builder().records(batch).build())
            .build()
        )
        response = self._client.bitable.v1.app_table_record.batch_delete(request)
        if not response.success():
            raise RuntimeError(f"批量删除多维表格记录失败: code={response.code} msg={response.msg}")

    def _delete_table_sync(self, app_token: str, table_id: str) -> None:
        from lark_oapi.api.bitable.v1 import DeleteAppTableRequest

        request = DeleteAppTableRequest.builder().app_token(app_token).table_id(table_id).build()
        response = self._client.bitable.v1.app_table.delete(request)
        if not response.success():
            raise RuntimeError(f"删除多维表格数据表失败: code={response.code} msg={response.msg}")

    def _list_records_sync(
        self,
        app_token: str,
        table_id: str,
        filter_expr: str | None,
    ) -> list[BitableRecord]:
        from lark_oapi.api.bitable.v1 import ListAppTableRecordRequest

        records: list[BitableRecord] = []
        page_token: str | None = None
        while True:
            builder = (
                ListAppTableRecordRequest.builder()
                .app_token(app_token)
                .table_id(table_id)
                .page_size(MAX_BITABLE_BATCH_SIZE)
            )
            if filter_expr:
                builder = builder.filter(filter_expr)
            if page_token:
                builder = builder.page_token(page_token)
            response = self._client.bitable.v1.app_table_record.list(builder.build())
            if not response.success() or response.data is None:
                raise RuntimeError(f"拉取多维表格记录失败: code={response.code} msg={response.msg}")
            for item in response.data.items or []:
                records.append(
                    BitableRecord(
                        record_id=str(item.record_id or ""),
                        fields=dict(item.fields or {}),
                    )
                )
            if not response.data.has_more or not response.data.page_token:
                break
            page_token = str(response.data.page_token)
        return records

    async def create_app(
        self,
        name: str,
        *,
        time_zone: str = "Asia/Shanghai",
    ) -> BitableAppInfo:
        return await asyncio.to_thread(self._create_app_sync, name, time_zone)

    async def create_table(
        self,
        app_token: str,
        name: str,
        fields: list[BitableFieldSpec],
        *,
        default_view_name: str = "全部记录",
    ) -> str:
        return await asyncio.to_thread(
            self._create_table_sync, app_token, name, fields, default_view_name
        )

    async def create_view(
        self,
        app_token: str,
        table_id: str,
        view: BitableViewSpec,
    ) -> str:
        return await asyncio.to_thread(self._create_view_sync, app_token, table_id, view)

    async def add_collaborator(
        self,
        app_token: str,
        open_id: str,
        *,
        perm: str = "full_access",
    ) -> None:
        await asyncio.to_thread(self._add_collaborator_sync, app_token, open_id, perm)

    async def batch_create_records(
        self,
        app_token: str,
        table_id: str,
        records: list[dict[str, Any]],
        *,
        client_token: str | None = None,
    ) -> list[str]:
        created_ids: list[str] = []
        batches = iter_batches(records, MAX_BITABLE_BATCH_SIZE)
        for idx, batch in enumerate(batches):
            # 拆批后每批需要各自独立且仍为 UUIDv4 格式的幂等 token
            batch_token = (
                client_token
                if (client_token and len(batches) == 1)
                else (deterministic_uuid4(f"{client_token}|{idx}") if client_token else None)
            )
            ids = await asyncio.to_thread(
                self._batch_create_sync,
                app_token,
                table_id,
                batch,
                batch_token,
            )
            created_ids.extend(ids)
        return created_ids

    async def batch_update_records(
        self,
        app_token: str,
        table_id: str,
        records: list[BitableRecord],
    ) -> None:
        for batch in iter_batches(records, MAX_BITABLE_BATCH_SIZE):
            await asyncio.to_thread(self._batch_update_sync, app_token, table_id, batch)

    async def batch_delete_records(
        self,
        app_token: str,
        table_id: str,
        record_ids: list[str],
    ) -> None:
        for batch in iter_batches(record_ids, MAX_BITABLE_BATCH_SIZE):
            await asyncio.to_thread(self._batch_delete_sync, app_token, table_id, batch)

    async def delete_table(self, app_token: str, table_id: str) -> None:
        await asyncio.to_thread(self._delete_table_sync, app_token, table_id)

    async def list_records(
        self,
        app_token: str,
        table_id: str,
        *,
        filter_expr: str | None = None,
    ) -> list[BitableRecord]:
        return await asyncio.to_thread(self._list_records_sync, app_token, table_id, filter_expr)
