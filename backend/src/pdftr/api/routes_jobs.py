"""任务接口：创建、详情、删除、进度推送（SSE）、阅读器数据、文件、导出、重试。

不提供任务列表：任务 ID 是随机的，只有上传者知道；“我的任务”由前端保存在浏览器里。
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import ExitStack
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from pydantic import ValidationError

from pdftr.api.client_ip import resolve_client_ip
from pdftr.api.deps import _build_limits, container, pipeline, resolve_existing_job_secrets, resolve_upload_secrets
from pdftr.api.schemas import (
    DocumentOut,
    ErrorOut,
    ExportFormat,
    ExportPrepareOut,
    FlowDocumentOut,
    JobOut,
    RetranslateManyIn,
    RevisionOut,
    SegmentOut,
)
from pdftr.domain.job import JobOptions, JobStatus
from pdftr.domain.submissions import NOTICE_VERSION, SubmissionContext
from pdftr.pipeline import usecases
from pdftr.pipeline.runner import ExportResult, Pipeline
from pdftr.pipeline.secrets import Secrets
from pdftr.pipeline.versions import version_artifact
from pdftr.pipeline.workers import run_thread

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

PipelineDep = Annotated[Pipeline, Depends(pipeline)]
UploadSecretsDep = Annotated[Secrets, Depends(resolve_upload_secrets)]


def _maintenance_state(request: Request) -> tuple[bool, str]:
    c = container(request)
    if c.runtime_config is None:
        return False, ""
    sys_cfg = c.runtime_config.snapshot().data.system
    return sys_cfg.maintenance_mode, sys_cfg.site_notice


@router.post("", response_model=JobOut, status_code=202)
async def create_job(
    request: Request,
    p: PipelineDep,
    sec: UploadSecretsDep,
    file: Annotated[UploadFile, File()],
    options: Annotated[str, Form()] = "{}",
) -> JobOut:
    c = container(request)
    settings = c.settings
    try:
        opts = JobOptions.model_validate_json(options)
    except ValidationError as e:
        raise usecases.UserError("任务选项格式错误") from e

    if sec.channel_mode == "free":
        # 按本次实际选择的解析器（mineru-cloud / paddleocr-vl）精确校验站点解析凭据
        sec = c.free_secrets(require_parser=True, parser=opts.parser)

    limits = _build_limits(request, sec.channel_mode)

    user_agent = request.headers.get("user-agent")
    if settings.submission_audit_enabled:
        client_ip = resolve_client_ip(request, settings)
        context = SubmissionContext(
            submitter_ip=client_ip.address,
            ip_source=client_ip.source,
            notice_version=NOTICE_VERSION,
            user_agent=user_agent,
            channel_mode=sec.channel_mode,
            model_name=sec.llm_model,
        )
    else:
        context = SubmissionContext(
            user_agent=user_agent,
            channel_mode=sec.channel_mode,
            model_name=sec.llm_model,
        )
    already_reserved = getattr(request.state, "upload_reserved_mode", None) == sec.channel_mode
    job = await usecases.receive_upload(
        p,
        file.file,
        file.filename or "document.pdf",
        opts,
        sec,
        limits,
        context,
        already_reserved=already_reserved,
    )
    return JobOut.of(job)


@router.get("/{job_id}", response_model=JobOut)
def get_job(job_id: str, p: PipelineDep) -> JobOut:
    with p.content_access():
        return JobOut.of(
            usecases.get_job(p, job_id),
            p.active_expansion(job_id),
            is_demo=usecases.is_protected_job(p, job_id),
        )


@router.delete("/{job_id}", status_code=204)
def delete_job(job_id: str, p: PipelineDep) -> Response:
    usecases.delete_job(p, job_id)
    return Response(status_code=204)


@router.get("/{job_id}/events")
async def job_events(job_id: str, request: Request, p: PipelineDep) -> StreamingResponse:
    usecases.get_job(p, job_id)  # 响应开始前校验，未知任务仍返回正常的 404。

    async def stream() -> AsyncIterator[str]:
        q = p.deps.events.subscribe(job_id)
        try:
            # 先订阅再读取快照，避免任务在响应建立与订阅之间完成，导致漏掉唯一的完成事件。
            current = get_job(job_id, p)
            while True:
                yield f"data: {current.model_dump_json()}\n\n"
                if (
                    current.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED)
                    and not current.active_expansion
                ):
                    return
                if await request.is_disconnected():
                    return
                try:
                    event = await asyncio.wait_for(q.get(), timeout=15)
                except TimeoutError:
                    # 心跳保持连接并纠正漏掉的事件。
                    current = get_job(job_id, p)
                else:
                    if event.status is JobStatus.DONE and (
                        current.active_expansion is not None or p.active_expansion(job_id) is not None
                    ):
                        current = get_job(job_id, p)
                    else:
                        current = JobOut.of(event, is_demo=usecases.is_protected_job(p, job_id))
        finally:
            p.deps.events.unsubscribe(job_id, q)

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)


@router.get("/{job_id}/document", response_model=DocumentOut)
def get_document(job_id: str, p: PipelineDep) -> DocumentOut:
    view = usecases.document_view(p, job_id)
    document = DocumentOut.of(
        view.job,
        view.document,
        view.segments,
        view.links,
        view.outline,
        view.active_expansion,
        is_demo=usecases.is_protected_job(p, job_id),
    )
    document.flow = FlowDocumentOut.model_validate(view.flow) if view.flow is not None else None
    return document


async def _download_access() -> AsyncIterator[ExitStack]:
    # 默认请求作用域覆盖文件响应的发送阶段，响应结束或断开后才释放工件保护。
    with ExitStack() as access:
        yield access


@router.get(
    "/{job_id}/flow/markdown",
    response_class=Response,
    responses={
        200: {"content": {"text/markdown; charset=utf-8": {"schema": {"type": "string"}}}},
        400: {"description": "任务尚未完成", "model": ErrorOut},
        404: {"description": "任务不存在", "model": ErrorOut},
        409: {"description": "Markdown 快照已失效", "model": ErrorOut},
    },
)
async def flow_markdown(
    job_id: str,
    p: PipelineDep,
    v: Annotated[str, Query(pattern=r"^[0-9a-f]{16}$")],
    access: Annotated[ExitStack, Depends(_download_access)],
    mode: Literal["mono", "dual"] = "mono",
    download: bool = False,
) -> Response:
    if not access.enter_context(p.export_access(job_id)):
        raise usecases.NotFound("任务不存在")
    result = await usecases.flow_markdown(p, job_id, mode, v)
    headers = {"Cache-Control": "private, no-store"}
    if download:
        headers["Content-Disposition"] = _disposition(result.filename, "document.md")
    return FileResponse(result.path, media_type="text/markdown", headers=headers)


EXPORT_TIMEOUT_S = 300
_NO_STORE = {"Cache-Control": "no-store"}


@router.get("/{job_id}/files/{name}")
def get_file(
    job_id: str,
    name: Literal["original.pdf", "background.pdf"],
    p: PipelineDep,
    access: Annotated[ExitStack, Depends(_download_access)],
    v: Annotated[int | None, Query(ge=1)] = None,
) -> FileResponse:
    if not access.enter_context(p.export_access(job_id)):
        raise usecases.NotFound("任务不存在")
    job = usecases.get_job(p, job_id)
    cache = "private, max-age=3600"
    if name == "background.pdf":
        if v is not None and v > job.content_version:
            raise usecases.NotFound("文件版本尚未发布")
        path = version_artifact(p.deps.artifacts, job_id, v or job.content_version, name)
        if v is None:
            cache = "private, no-cache"
    else:
        path = p.deps.artifacts.path(job_id, name)
    if not path.is_file():
        raise usecases.NotFound("文件尚未生成")
    return FileResponse(path, media_type="application/pdf", headers={"Cache-Control": cache})


@router.get(
    "/{job_id}/blocks/{block_id}.png",
    responses={
        503: {
            "description": "裁图服务正忙",
            "model": ErrorOut,
            "headers": {"Retry-After": {"schema": {"type": "integer"}}},
        },
    },
)
async def get_block_png(
    job_id: str,
    block_id: str,
    p: PipelineDep,
    request: Request,
    access: Annotated[ExitStack, Depends(_download_access)],
    download: bool = False,
    v: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    """按 MinerU 版面坐标高清裁剪论文插图或表格为白底 PNG，供阅读台一键复制或保存。"""
    if not access.enter_context(p.export_access(job_id)):
        raise usecases.NotFound("任务不存在")
    path = await usecases.block_crop(p, job_id, block_id, v)
    headers = {"Cache-Control": "private, max-age=900, immutable" if v is not None else "private, no-cache"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{block_id}.png"'
    stat = await run_thread(path.stat)
    file = FileResponse(path, media_type="image/png", stat_result=stat, headers=headers)
    tags = request.headers.get("If-None-Match", "").split(",")
    if any(tag.strip().removeprefix("W/") in ("*", file.headers["ETag"]) for tag in tags):
        return Response(status_code=304, headers={**headers, "ETag": file.headers["ETag"]})
    return file


def _disposition(filename: str, fallback: str) -> str:
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


async def _export_with_timeout(
    p: Pipeline, job_id: str, mode: Literal["mono", "dual"], side: Literal["left", "right"], format: ExportFormat
) -> ExportResult:
    try:
        async with asyncio.timeout(EXPORT_TIMEOUT_S):
            return await usecases.prepare_export(p, job_id, mode, side, format)
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="PDF 准备超过 5 分钟，请稍后重试") from exc


@router.get("/{job_id}/export")
async def export_job(
    job_id: str,
    p: PipelineDep,
    access: Annotated[ExitStack, Depends(_download_access)],
    mode: Literal["mono", "dual"] = "mono",
    side: Literal["left", "right"] = "right",  # 双语对照时译文放在左边还是右边
    snapshot: str | None = Query(default=None, pattern=r"^[0-9a-f]{16}$"),
    format: ExportFormat = "pdf",
) -> Response:
    if format == "markdown":
        digest = snapshot or await run_thread(usecases.markdown_snapshot, p, job_id, mode)
        return RedirectResponse(usecases.export_download_url(job_id, mode, side, digest, format), headers=_NO_STORE)
    result = await _export_with_timeout(p, job_id, mode, side, format) if snapshot is None else None
    if not access.enter_context(p.export_access(job_id)):
        raise usecases.NotFound("导出文件尚未生成")
    if snapshot is not None:
        result = await run_thread(usecases.published_export, p, job_id, mode, side, snapshot, format)
    if result is None or not result.path.is_file():
        raise usecases.NotFound("导出文件尚未生成")
    if format == "html":
        media, fallback = "text/html; charset=utf-8", "document.html"
    elif format == "markdown_zip":
        media, fallback = "application/zip", "document.zip"
    else:
        media, fallback = "application/pdf", "translated.pdf"
    return FileResponse(
        result.path, media_type=media,
        headers={**_NO_STORE, "Content-Disposition": _disposition(result.filename, fallback)},
    )  # fmt: skip


@router.post("/{job_id}/export/prepare", response_model=ExportPrepareOut)
async def prepare_export(
    job_id: str,
    p: PipelineDep,
    mode: Literal["mono", "dual"] = "mono",
    side: Literal["left", "right"] = "right",
    format: ExportFormat = "pdf",
) -> ExportPrepareOut:
    """先生成或命中导出缓存，再让前端启动可见的浏览器下载。"""
    result = await _export_with_timeout(p, job_id, mode, side, format)
    return ExportPrepareOut(
        filename=result.filename,
        download_url=usecases.export_download_url(job_id, mode, side, result.digest, format),
        size_bytes=result.size_bytes,
        overflow_pages=list(result.overflow_pages),
    )


@router.get("/{job_id}/terms", response_model=list[usecases.TermUse])
def job_terms(job_id: str, p: PipelineDep) -> list[usecases.TermUse]:
    """这篇论文用到的术语：来源与出现在哪几段。"""
    return usecases.job_terms(p, job_id)


@router.post("/{job_id}/retranslate", response_model=list[SegmentOut])
async def retranslate_many(
    job_id: str,
    body: RetranslateManyIn,
    request: Request,
    p: PipelineDep,
) -> list[SegmentOut]:
    """一次重翻多段（最多 20 段），如改了术语译法后重翻用到它的段落。"""
    maintenance_mode, site_notice = _maintenance_state(request)
    job = usecases.get_job(p, job_id)
    usecases.ensure_mutable_job(p, job_id)
    sec = resolve_existing_job_secrets(request, job, for_retranslate=True)
    segs = await usecases.retranslate_segments(
        p,
        job_id,
        body.segment_ids,
        body.quality,
        sec,
        body.user_terms,
        maintenance_mode=maintenance_mode,
        site_notice=site_notice,
    )
    return [SegmentOut.of(s) for s in segs]


@router.get("/{job_id}/revisions", response_model=list[RevisionOut])
def list_revisions(job_id: str, p: PipelineDep) -> list[RevisionOut]:
    """手动修改记录（保存修改、重翻、精修、撤回），按时间先后。"""
    return [RevisionOut.of(r) for r in usecases.revisions(p, job_id)]


@router.post("/{job_id}/cancel", response_model=JobOut, status_code=202)
async def cancel_job(job_id: str, p: PipelineDep) -> JobOut:
    """取消排队中或进行中的任务（异步生效：状态随后变为 cancelled）。"""
    return JobOut.of(usecases.cancel_job(p, job_id))


@router.post("/{job_id}/retry", response_model=JobOut, status_code=202)
async def retry_job(job_id: str, request: Request, p: PipelineDep) -> JobOut:
    # 必须是 async：同步路由在线程池里执行，那里没有事件循环，无法创建后台任务
    job = usecases.get_job(p, job_id)
    usecases.ensure_mutable_job(p, job_id)
    sec = resolve_existing_job_secrets(request, job)
    limits = _build_limits(request, sec.channel_mode)
    return JobOut.of(
        usecases.retry_job(
            p,
            job_id,
            sec,
            limits=limits,
            maintenance_mode=limits.maintenance_mode,
            site_notice=limits.site_notice,
        )
    )
