"""公开示例（Demo）任务保护与防过期测试：验证永不自动清理、全站读接口可用、公网写接口全部拦截。"""

from __future__ import annotations

import base64
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pymupdf
from fastapi.testclient import TestClient

from pdftr.api.app import create_app
from pdftr.config import Settings
from pdftr.container import Container, build_container
from pdftr.domain.admin import hash_password
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import (
    Block,
    BlockStyle,
    BlockType,
    DocMeta,
    Document,
    Page,
    PageKind,
    Revision,
    Segment,
    SegmentPart,
    SegmentStatus,
)
from pdftr.domain.job import Job, JobStatus
from pdftr.pipeline import usecases
from pdftr.pipeline.versions import version_artifact

DEMO_JOB_ID = "d000000000000001"
OTHER_JOB_ID = "e000000000000002"
ORIGIN = "https://admin.test"
PASSWORD = "synthetic-demo-admin-pass"


def _seed_job(
    container: Container,
    job_id: str,
    *,
    filename: str = "Attention-Is-All-You-Need.pdf",
    status: JobStatus = JobStatus.DONE,
    expires_at: datetime | None = None,
    with_revision: bool = False,
) -> tuple[str, int | None]:
    store = container.pipeline.deps.store
    artifacts = container.pipeline.deps.artifacts
    pdf = pymupdf.open()
    pdf.new_page(width=595, height=842)
    orig = artifacts.path(job_id, "original.pdf")
    orig.parent.mkdir(parents=True, exist_ok=True)
    pdf.save(orig)
    if status is JobStatus.DONE:
        bg = version_artifact(artifacts, job_id, 1, "background.pdf")
        bg.parent.mkdir(parents=True, exist_ok=True)
        pdf.save(bg)
    pdf.close()

    rect = Rect(x0=72, y0=100, x1=420, y1=140)
    block = Block(
        id="p0-b0",
        page=0,
        type=BlockType.TEXT,
        bbox=rect,
        order=0,
        style=BlockStyle(font_size=10),
        translatable=True,
    )
    doc = Document(
        job_id=job_id,
        pages=[Page(index=0, width=595, height=842, kind=PageKind.NATIVE, blocks=[block])],
        meta=DocMeta(title="Attention Is All You Need"),
    )
    ir_path = version_artifact(artifacts, job_id, 1, "ir.json")
    ir_path.parent.mkdir(parents=True, exist_ok=True)
    ir_path.write_text(doc.model_dump_json(), encoding="utf-8")

    store.create_job(
        Job(
            id=job_id,
            filename=filename,
            status=status,
            stage="done" if status is JobStatus.DONE else "translate",
            page_count=1,
            expires_at=expires_at,
        )
    )
    seg_id = f"seg-{job_id[-4:]}"
    store.replace_segments(
        job_id,
        [
            Segment(
                id=seg_id,
                job_id=job_id,
                block_ids=["p0-b0"],
                source="The dominant sequence transduction models.",
                target="主流的序列转换模型。",
                parts=[SegmentPart(block_id="p0-b0", chars=41)],
                status=SegmentStatus.DONE,
            )
        ],
    )
    rev_id: int | None = None
    if with_revision:
        rev = store.add_revision(
            Revision(
                job_id=job_id,
                segment_id=seg_id,
                action="edit",
                before="原译文",
                before_status=SegmentStatus.DONE,
                after="主流的序列转换模型。",
                after_status=SegmentStatus.EDITED,
            )
        )
        rev_id = rev.id
    return seg_id, rev_id


def test_purge_expired_preserves_demo_job_and_clears_expiration(tmp_path: Path) -> None:
    past = datetime.now(UTC) - timedelta(hours=2)
    container = build_container(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            data_dir=tmp_path,
            glossary_sources="",
            demo_job_id=DEMO_JOB_ID,
            retention_hours=24,
        )
    )
    try:
        _seed_job(container, DEMO_JOB_ID, expires_at=past)
        _seed_job(container, OTHER_JOB_ID, filename="expired.pdf", expires_at=past)

        removed = usecases.purge_expired(container.pipeline, 24)
        assert removed == 1

        # 受保护示例任务既不会被删，也不会再保留 expires_at（避免倒计时提示误出现或次日误删）
        demo = container.pipeline.deps.store.get_job(DEMO_JOB_ID)
        assert demo is not None
        assert demo.expires_at is None
        assert container.pipeline.deps.artifacts.path(DEMO_JOB_ID, "original.pdf").is_file()
        assert container.pipeline.deps.store.get_job(OTHER_JOB_ID) is None
    finally:
        container.close()


def test_demo_job_readable_and_mutations_rejected_with_403(tmp_path: Path) -> None:
    future = datetime.now(UTC) + timedelta(hours=24)
    container = build_container(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            data_dir=tmp_path,
            glossary_sources="",
            demo_job_id=DEMO_JOB_ID,
            demo_title="Attention Is All You Need（Transformer 开山之作）",
        )
    )
    try:
        with TestClient(create_app(container)) as client:
            seg_id, rev_id = _seed_job(container, DEMO_JOB_ID, expires_at=future, with_revision=True)
            assert rev_id is not None

            cfg = client.get("/api/config")
            assert cfg.status_code == 200
            assert cfg.json()["demo_job_id"] == DEMO_JOB_ID
            assert cfg.json()["demo_title"] == "Attention Is All You Need（Transformer 开山之作）"

            # 读接口与导出接口正常放行，且 JobOut 标记 is_demo=True、expires_at=None
            job_resp = client.get(f"/api/jobs/{DEMO_JOB_ID}")
            assert job_resp.status_code == 200
            assert job_resp.json()["is_demo"] is True
            assert job_resp.json()["expires_at"] is None

            doc_resp = client.get(f"/api/jobs/{DEMO_JOB_ID}/document")
            assert doc_resp.status_code == 200
            assert doc_resp.json()["job"]["is_demo"] is True
            assert doc_resp.json()["job"]["expires_at"] is None

            assert client.get(f"/api/jobs/{DEMO_JOB_ID}/files/original.pdf").status_code == 200
            assert client.post(f"/api/jobs/{DEMO_JOB_ID}/export/prepare?mode=dual&side=right").status_code == 200

            # 全部写接口统一拒绝并返回 403
            assert client.delete(f"/api/jobs/{DEMO_JOB_ID}").status_code == 403
            assert client.post(f"/api/jobs/{DEMO_JOB_ID}/cancel").status_code == 403
            assert client.post(f"/api/jobs/{DEMO_JOB_ID}/retry").status_code == 403
            assert client.post(f"/api/jobs/{DEMO_JOB_ID}/expand-pages", json={"pages": [0]}).status_code == 403
            assert client.patch(f"/api/segments/{seg_id}", json={"target": "篡改译文"}).status_code == 403
            assert client.post(f"/api/segments/{seg_id}/retranslate", json={"quality": "default"}).status_code == 403
            assert (
                client.post(f"/api/jobs/{DEMO_JOB_ID}/retranslate", json={"segment_ids": [seg_id]}).status_code == 403
            )
            assert client.post(f"/api/segments/revisions/{rev_id}/revert").status_code == 403

            # 即使写请求被拦截，原任务与译文毫发无损
            still_there = client.get(f"/api/jobs/{DEMO_JOB_ID}/document")
            assert still_there.status_code == 200
            assert still_there.json()["segments"][0]["target"] == "主流的序列转换模型。"
    finally:
        container.close()


def test_admin_hot_config_demo_job_and_validation(tmp_path: Path) -> None:
    pw_hash = hash_password(PASSWORD)
    secret_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    container = build_container(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            data_dir=tmp_path,
            glossary_sources="",
            admin_password_hash=pw_hash,
            admin_origin=ORIGIN,
            trusted_proxy_cidrs=("127.0.0.1/32",),
            config_secret_key=secret_key,
        )
    )
    try:
        with TestClient(create_app(container), base_url=ORIGIN) as client:
            login = client.post("/api/admin/session", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
            assert login.status_code == 200
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}

            # 1. 非法格式 demo_job_id 返回 422 且不回显非法输入
            cfg_now = client.get("/api/admin/config").json()
            bad = client.put(
                "/api/admin/config/system",
                json={
                    **cfg_now["system"],
                    "expected_revision": cfg_now["revision"],
                    "demo_job_id": "BAD-DEMO-VALUE",
                },
                headers=headers,
            )
            assert bad.status_code == 422
            assert "BAD-DEMO-VALUE" not in bad.text
            assert bad.json()["detail"][0]["loc"][-1] == "demo_job_id"

            # 2. 先绑定尚不存在的任务 ID：/api/config 自动降级隐藏以防死链
            ok_pending = client.put(
                "/api/admin/config/system",
                json={
                    **cfg_now["system"],
                    "expected_revision": cfg_now["revision"],
                    "demo_job_id": DEMO_JOB_ID,
                    "demo_title": "Attention Is All You Need",
                },
                headers=headers,
            )
            assert ok_pending.status_code == 200
            assert client.get("/api/config").json()["demo_job_id"] == ""

            # 3. 当该任务仅处于运行中/未完成时依然隐藏，直到 DONE 后立即开放并在删写接口受 403 保护
            _seed_job(container, DEMO_JOB_ID, status=JobStatus.RUNNING)
            assert client.get("/api/config").json()["demo_job_id"] == ""

            done_job = container.pipeline.deps.store.get_job(DEMO_JOB_ID)
            assert done_job is not None
            done_job.status = JobStatus.DONE
            container.pipeline.deps.store.save_job(done_job)

            pub = client.get("/api/config").json()
            assert pub["demo_job_id"] == DEMO_JOB_ID
            assert pub["demo_title"] == "Attention Is All You Need"
            assert client.delete(f"/api/jobs/{DEMO_JOB_ID}").status_code == 403
    finally:
        container.close()
