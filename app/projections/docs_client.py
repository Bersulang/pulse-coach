import asyncio
from dataclasses import dataclass
from typing import Literal, Protocol

from app.projections.capabilities import (
    CapabilityName,
    CapabilityUnavailable,
    is_capability_unavailable_error,
)

DocBlockKind = Literal[
    "heading1",
    "heading2",
    "heading3",
    "text",
    "bullet",
    "divider",
    "table",
]

_MAX_DOCX_BATCH_SIZE = 50


@dataclass(frozen=True)
class DocBlock:
    """飞书云文档抽象块规格（支持标题、正文、无序列表、表格、分割线与锚点标识）。"""

    kind: DocBlockKind
    text: str = ""
    link_url: str | None = None
    rows: tuple[tuple[str, ...], ...] = ()
    anchor_key: str | None = None


@dataclass(frozen=True)
class CreatedDoc:
    """新建云文档元信息。"""

    document_id: str
    url: str


class DocsClient(Protocol):
    """飞书云文档客户端抽象协议（真实实现基于 lark-oapi docx.v1 + drive.v1）。"""

    async def create_document(self, title: str) -> CreatedDoc: ...

    async def append_blocks(
        self,
        document_id: str,
        blocks: list[DocBlock],
    ) -> dict[str, str]: ...

    async def add_collaborator(
        self,
        document_id: str,
        open_id: str,
        *,
        perm: str = "view",
    ) -> None: ...


class FeishuDocsClient:
    """基于 lark-oapi docx.v1 与 drive.v1 的真实飞书云文档客户端（应用身份）。"""

    def __init__(self, app_id: str, app_secret: str) -> None:
        import lark_oapi as lark

        self._client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    @staticmethod
    def _raise_for_response(
        action: str,
        response: object,
        *,
        capability: CapabilityName = "docs",
    ) -> None:
        code = getattr(response, "code", None)
        msg = str(getattr(response, "msg", "") or "")
        if is_capability_unavailable_error(code, msg):
            raise CapabilityUnavailable(
                capability,
                f"{action}: code={code} msg={msg}",
                code=code,
            )
        raise RuntimeError(f"{action}失败: code={code} msg={msg}")

    @staticmethod
    def _build_text_obj(text: str, *, link_url: str | None = None) -> object:
        from lark_oapi.api.docx.v1 import Link, Text, TextElement, TextElementStyle, TextRun

        run_builder = TextRun.builder().content(text)
        if link_url:
            run_builder = run_builder.text_element_style(
                TextElementStyle.builder().link(Link.builder().url(link_url).build()).build()
            )
        element = TextElement.builder().text_run(run_builder.build()).build()
        return Text.builder().elements([element]).build()

    @classmethod
    def _build_simple_block(cls, spec: DocBlock) -> object:
        from lark_oapi.api.docx.v1 import Block, Divider

        text_obj = cls._build_text_obj(spec.text, link_url=spec.link_url)
        if spec.kind == "heading1":
            return Block.builder().block_type(3).heading1(text_obj).build()  # type: ignore[arg-type]
        if spec.kind == "heading2":
            return Block.builder().block_type(4).heading2(text_obj).build()  # type: ignore[arg-type]
        if spec.kind == "heading3":
            return Block.builder().block_type(5).heading3(text_obj).build()  # type: ignore[arg-type]
        if spec.kind == "bullet":
            return Block.builder().block_type(12).bullet(text_obj).build()  # type: ignore[arg-type]
        if spec.kind == "divider":
            return Block.builder().block_type(22).divider(Divider.builder().build()).build()
        return Block.builder().block_type(2).text(text_obj).build()  # type: ignore[arg-type]

    def _create_document_sync(self, title: str) -> CreatedDoc:
        from lark_oapi.api.docx.v1 import CreateDocumentRequest, CreateDocumentRequestBody

        request = (
            CreateDocumentRequest.builder()
            .request_body(CreateDocumentRequestBody.builder().title(title).build())
            .build()
        )
        response = self._client.docx.v1.document.create(request)
        if not response.success() or response.data is None or response.data.document is None:
            self._raise_for_response("创建飞书云文档", response)
        doc_id = str(response.data.document.document_id or "")
        return CreatedDoc(document_id=doc_id, url=f"https://feishu.cn/docx/{doc_id}")

    def _append_children_batch_sync(
        self,
        document_id: str,
        parent_block_id: str,
        sdk_blocks: list[object],
    ) -> list[object]:
        from lark_oapi.api.docx.v1 import (
            CreateDocumentBlockChildrenRequest,
            CreateDocumentBlockChildrenRequestBody,
        )

        request = (
            CreateDocumentBlockChildrenRequest.builder()
            .document_id(document_id)
            .block_id(parent_block_id)
            .request_body(
                CreateDocumentBlockChildrenRequestBody.builder()
                .children(sdk_blocks)  # type: ignore[arg-type]
                .index(-1)
                .build()
            )
            .build()
        )
        response = self._client.docx.v1.document_block_children.create(request)
        if not response.success():
            self._raise_for_response("写入飞书云文档内容块", response)
        if response.data is None or not response.data.children:
            return []
        return list(response.data.children)

    def _append_table_sync(self, document_id: str, spec: DocBlock) -> str | None:
        from lark_oapi.api.docx.v1 import Block, Table, TableProperty

        if not spec.rows:
            return None
        row_count = len(spec.rows)
        col_count = max(len(r) for r in spec.rows)
        if col_count <= 0:
            return None

        table_block = (
            Block.builder()
            .block_type(31)
            .table(
                Table.builder()
                .property(
                    TableProperty.builder()
                    .row_size(row_count)
                    .column_size(col_count)
                    .header_row(True)
                    .build()
                )
                .build()
            )
            .build()
        )
        created = self._append_children_batch_sync(document_id, document_id, [table_block])
        if not created:
            return None
        created_table = created[0]
        cell_ids = list(getattr(created_table, "children", None) or [])
        flat_cells: list[str] = []
        for row in spec.rows:
            padded = list(row) + [""] * (col_count - len(row))
            flat_cells.extend(padded[:col_count])

        for cell_id, cell_text in zip(cell_ids, flat_cells, strict=False):
            if not cell_text:
                continue
            cell_block = (
                Block.builder()
                .block_type(2)
                .text(self._build_text_obj(cell_text))  # type: ignore[arg-type]
                .build()
            )
            self._append_children_batch_sync(document_id, str(cell_id), [cell_block])

        raw_id = getattr(created_table, "block_id", None)
        return str(raw_id) if raw_id else None

    def _append_blocks_sync(
        self,
        document_id: str,
        blocks: list[DocBlock],
    ) -> dict[str, str]:
        anchors: dict[str, str] = {}
        pending_specs: list[DocBlock] = []

        def _flush_pending() -> None:
            if not pending_specs:
                return
            for i in range(0, len(pending_specs), _MAX_DOCX_BATCH_SIZE):
                chunk = pending_specs[i : i + _MAX_DOCX_BATCH_SIZE]
                sdk_blocks = [self._build_simple_block(b) for b in chunk]
                created = self._append_children_batch_sync(document_id, document_id, sdk_blocks)
                for spec, child in zip(chunk, created, strict=False):
                    block_id = getattr(child, "block_id", None)
                    if spec.anchor_key and block_id:
                        anchors[spec.anchor_key] = str(block_id)
            pending_specs.clear()

        for spec in blocks:
            if spec.kind == "table":
                _flush_pending()
                table_block_id = self._append_table_sync(document_id, spec)
                if spec.anchor_key and table_block_id:
                    anchors[spec.anchor_key] = table_block_id
            else:
                pending_specs.append(spec)
        _flush_pending()
        return anchors

    def _add_collaborator_sync(self, document_id: str, open_id: str, perm: str) -> None:
        from lark_oapi.api.drive.v1 import BaseMember, CreatePermissionMemberRequest

        request = (
            CreatePermissionMemberRequest.builder()
            .token(document_id)
            .type("docx")
            .need_notification(False)
            .request_body(
                BaseMember.builder().member_type("openid").member_id(open_id).perm(perm).build()
            )
            .build()
        )
        response = self._client.drive.v1.permission_member.create(request)
        if not response.success():
            self._raise_for_response("添加飞书云文档协作者", response)

    async def create_document(self, title: str) -> CreatedDoc:
        return await asyncio.to_thread(self._create_document_sync, title)

    async def append_blocks(
        self,
        document_id: str,
        blocks: list[DocBlock],
    ) -> dict[str, str]:
        return await asyncio.to_thread(self._append_blocks_sync, document_id, blocks)

    async def add_collaborator(
        self,
        document_id: str,
        open_id: str,
        *,
        perm: str = "view",
    ) -> None:
        await asyncio.to_thread(self._add_collaborator_sync, document_id, open_id, perm)
