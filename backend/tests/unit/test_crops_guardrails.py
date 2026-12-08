"""验证裁图工作进程与 HTTP、缓存、回收护栏。"""

import asyncio
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from time import monotonic, sleep

import pymupdf
import pytest
from fastapi.testclient import TestClient

from pdftr.api.app import create_app
from pdftr.config import Settings
from pdftr.container import build_container
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, Document, Page
from pdftr.domain.job import Job, JobStatus
from pdftr.pipeline.crops import CropBusy, CropMissing, CropService, _Worker
from pdftr.pipeline.versions import purge_versions
from pdftr.rendering.background import crop_block_png
from pdftr.rendering.crop_worker import CropSpec

JOB = "ab1234567890cdef"


def seed(tmp_path, crop_service):
    c = build_container(Settings(data_dir=tmp_path, glossary_sources=""), {"crops": crop_service})
    deps = c.pipeline.deps
    pdf_path = deps.artifacts.path(JOB, "original.pdf")
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=600, height=800)
        page.draw_rect(pymupdf.Rect(25, 30, 400, 220), fill=(0.5, 0.75, 0.9))
        pdf.save(pdf_path)
    kinds = [BlockType.FIGURE, BlockType.TABLE, BlockType.FORMULA, BlockType.CODE]
    blocks = [
        Block(id=f"b{i}", page=0, type=kinds[i % 4], order=i, bbox=Rect.of((25, 30, 400, 220)),
              style=BlockStyle(font_size=10), translatable=False)
        for i in range(12)
    ]  # fmt: skip
    doc = Document(job_id=JOB, pages=[Page(index=0, width=600, height=800, blocks=blocks)])
    deps.artifacts.path(JOB, "ir.json").write_text(doc.model_dump_json(), encoding="utf-8")
    deps.store.create_job(Job(id=JOB, filename="synthetic.pdf", status=JobStatus.DONE, stage="done", page_count=1))
    return c, doc


def test_crop_cache_http_etag_304_range_and_single_worker_idle(tmp_path, monkeypatch):
    service = CropService(idle_s=0.8, wait_s=10)
    c, _ = seed(tmp_path, service)
    spawned = []
    spawn = _Worker.spawn

    def record(idle):
        worker = spawn(idle)
        spawned.append(worker)
        return worker

    monkeypatch.setattr(_Worker, "spawn", staticmethod(record))
    try:
        with TestClient(create_app(c)) as client:
            base = f"/api/jobs/{JOB}/blocks/"
            first = client.get(base + "b2.png?v=1")
            assert first.status_code == 200 and first.content.startswith(b"\x89PNG")
            assert first.headers["cache-control"] == "private, max-age=900, immutable"
            assert client.get(base + "b3.png").headers["cache-control"] == "private, no-cache"
            assert len(spawned) == 1 and spawned[0].process.is_alive()
            partial = client.get(base + "b2.png?v=1", headers={"Range": "bytes=0-3"})
            assert partial.status_code == 206 and partial.content == b"\x89PNG"
            cached = client.get(base + "b2.png?v=1", headers={"If-None-Match": "W/" + first.headers["etag"]})
            assert cached.status_code == 304 and not cached.content and cached.headers["etag"] == first.headers["etag"]
            bad = client.get(base + "b2.png?v=2")
            assert bad.status_code == 404 and bad.headers["cache-control"] == "no-store"
            deadline = monotonic() + 4
            while not spawned[0].closed and monotonic() < deadline:
                sleep(0.03)
            assert spawned[0].closed
    finally:
        c.close()


def test_queue_full_response_same_key_merges_and_local_export_reuses_flight(tmp_path, monkeypatch):
    service = CropService(wait_s=10)
    c, _ = seed(tmp_path, service)
    started, resume = threading.Event(), threading.Event()
    dispatches = []
    dispatch = service._dispatch

    def blocked(worker, spec):
        dispatches.append(spec.output.name)
        started.set()
        assert resume.wait(8)
        return dispatch(worker, spec)

    monkeypatch.setattr(service, "_dispatch", blocked)
    try:
        with TestClient(create_app(c)) as client, ThreadPoolExecutor(max_workers=11) as pool:
            base = f"/api/jobs/{JOB}/blocks/"
            active = pool.submit(client.get, base + "b0.png?v=1")
            try:
                assert started.wait(5)
                peer = pool.submit(client.get, base + "b0.png?v=1")
                queue = [pool.submit(client.get, base + f"b{i}.png?v=1") for i in range(1, 9)]
                deadline = monotonic() + 4
                while len(service.futures()) < 9 and monotonic() < deadline:
                    sleep(0.02)
                assert len(service.futures()) == 9
                busy = client.get(base + "b9.png?v=1")
                assert busy.status_code == 503 and busy.headers["retry-after"] == "2"
                assert busy.headers["cache-control"] == "no-store" and isinstance(busy.json()["detail"], str)
                deps = c.pipeline.deps
                original = deps.artifacts.path(JOB, "original.pdf")
                spec = CropSpec(original, 0, Rect.of((25, 30, 400, 220)), original.parent / "crops/b0.png")
                local = pool.submit(service.for_export, (JOB, 1, "b0"), spec)
            finally:
                resume.set()
            assert active.result(6).content == peer.result(6).content
            assert local.result(6) == spec.output
            assert all(response.result(6).status_code == 200 for response in queue)
            assert dispatches.count("b0.png") == 1 and len(dispatches) == 9
    finally:
        resume.set()
        c.close()


def test_waiter_cap_and_wait_timeout_without_duplicate_work(tmp_path):
    service = CropService(wait_s=0.08)
    c, _ = seed(tmp_path, service)
    original = c.pipeline.deps.artifacts.path(JOB, "original.pdf")
    spec = CropSpec(original, 0, Rect.of((25, 30, 400, 220)), original.parent / "crops/b0.png")

    async def check():
        key = (JOB, 1, "b0")
        future = service._flights[key] = Future()
        requests = [asyncio.create_task(service.get(key, spec, lambda: nullcontext(True))) for _ in range(16)]
        await asyncio.sleep(0)
        try:
            with pytest.raises(CropBusy):
                await service.get(key, spec, lambda: nullcontext(True))
            results = await asyncio.gather(*requests, return_exceptions=True)
            assert all(isinstance(item, CropBusy) for item in results)
            assert service.futures() == [future] and not future.cancelled()
        finally:
            service._flights.pop(key)
            future.set_result(None)

    try:
        asyncio.run(check())
    finally:
        c.close()


def test_first_version_crops_and_cached_index_are_reclaimed(tmp_path):
    service = CropService()
    c, doc = seed(tmp_path, service)
    deps = c.pipeline.deps
    try:
        spec = service.request(deps.artifacts, JOB, 1, "b1", lambda: doc)
        spec.output.parent.mkdir()
        spec.output.touch()
        root = deps.artifacts.job_dir(JOB)
        v2 = root / "versions/v2"
        v2.mkdir(parents=True)
        job = Job(id=JOB, filename="synthetic.pdf", content_version=2)
        now = datetime.now(UTC)
        purge_versions(deps.artifacts, job, now)
        assert spec.output.is_file()
        purge_versions(deps.artifacts, job, now + timedelta(seconds=901))
        assert not spec.output.parent.exists()
        with pytest.raises(CropMissing):
            service.request(deps.artifacts, JOB, 1, "b1", lambda: doc)
    finally:
        c.close()


def test_pixel_budget_is_enforced_for_large_crops(tmp_path):
    path = tmp_path / "large.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=3200, height=2700)
        doc.save(path)
    png = crop_block_png(path, 0, Rect.of((0, 0, 3200, 2700)))
    pix = pymupdf.Pixmap(png)
    assert pix.n == 3 and not pix.alpha and max(pix.width, pix.height) <= 3200
    assert pix.width * pix.height <= 4_000_000


def test_dispatch_timeout_reaps_worker_and_later_request_recovers(tmp_path, monkeypatch):
    service = CropService(wait_s=10)
    c, _ = seed(tmp_path, service)
    dispatch = service._dispatch
    workers = []

    def timeout_first(worker, spec):
        workers.append(worker)
        if len(workers) != 1:
            return dispatch(worker, spec)
        limit = service.dispatch_s
        service.dispatch_s = 0
        try:
            return dispatch(worker, spec)
        finally:
            service.dispatch_s = limit

    monkeypatch.setattr(service, "_dispatch", timeout_first)
    try:
        with TestClient(create_app(c)) as client:
            base = f"/api/jobs/{JOB}/blocks/"
            failure = client.get(base + "b0.png")
            assert failure.status_code == 503 and failure.headers["retry-after"] == "2"
            assert workers[0].closed
            directory = c.pipeline.deps.artifacts.job_dir(JOB) / "crops"
            assert not list(directory.glob("*.part"))
            success = client.get(base + "b1.png")
            assert success.status_code == 200 and len(workers) == 2 and workers[1].process.is_alive()
            assert asyncio.run(c.pipeline.wait_all(0))
    finally:
        c.close()
