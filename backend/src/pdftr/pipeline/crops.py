"""裁图单路调度、版本索引与导出缓存复用。"""

import asyncio
import logging
import multiprocessing
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from tempfile import NamedTemporaryFile

from pdftr.domain.geometry import Rect
from pdftr.domain.ids import ARTIFACT_BLOCK_ID
from pdftr.domain.ir import Document
from pdftr.domain.reflow import MEDIA_TYPES, valid_box
from pdftr.pipeline.versions import version_artifact
from pdftr.rendering.crop_worker import CropSpec, crop_to_path, worker_main
from pdftr.storage.port import ArtifactStore

_IDLE_S = 30.0
_WAIT_S = 15.0
_DISPATCH_S = 15.0
_MAX_QUEUE = 8
_MAX_WAITERS = 16
_INDEX_VERSIONS = 8
_INDEX_BLOCKS = 32_768
log = logging.getLogger(__name__)

type CropKey = tuple[str, int, str]
type Index = dict[str, tuple[int, Rect]]
type Hold = Callable[[], AbstractContextManager[bool]]


class CropBusy(RuntimeError):
    """裁图通道短期饱和，客户端可按独立的短退避重试。"""


class CropFailure(RuntimeError):
    """裁图进程异常，响应不携带工件路径。"""


class CropMissing(LookupError):
    """版面版本或可裁剪区域不存在。"""


def _busy() -> CropBusy:
    return CropBusy("裁图服务正忙，请稍后重试")


@dataclass(slots=True)
class _Flight:
    key: CropKey
    spec: CropSpec
    future: Future[Path | None]
    expires: float
    access: ExitStack


@dataclass(slots=True)
class _Worker:
    process: BaseProcess
    connection: Connection
    closed: bool = False

    @classmethod
    def spawn(cls, idle_s: float) -> "_Worker":
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=worker_main, args=(child, idle_s + 1), daemon=True, name="pdftr-crop")
        try:
            proc.start()
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        return cls(proc, parent)

    def close(self, *, kill: bool = False) -> None:
        if self.closed:
            return
        self.closed = True
        self.connection.close()
        if kill and self.process.is_alive():
            self.process.terminate()
        self.process.join(0.5)
        if self.process.is_alive():
            self.process.kill()
            self.process.join()
        self.process.close()


class CropService:
    def __init__(self, *, idle_s: float = _IDLE_S, wait_s: float = _WAIT_S, dispatch_s: float = _DISPATCH_S) -> None:
        self.idle_s = idle_s
        self.wait_s = wait_s
        self.dispatch_s = dispatch_s
        self._state = threading.Condition()
        self._index_lock = threading.Lock()
        self._index: OrderedDict[tuple[str, int], tuple[tuple[int, int], Index]] = OrderedDict()
        self._index_size = 0
        self._flights: dict[CropKey, Future[Path | None]] = {}
        self._http_waiters: dict[CropKey, int] = {}
        self._queue: deque[_Flight] = deque()
        self._active: _Flight | None = None
        self._thread: threading.Thread | None = None
        self._stopping = False

    def request(
        self, artifacts: ArtifactStore, job_id: str, version: int, block_id: str, load: Callable[[], Document]
    ) -> CropSpec:
        """磁盘版面为准，LRU 仅持有少量可裁图块坐标。"""
        if not ARTIFACT_BLOCK_ID.fullmatch(block_id):
            raise CropMissing("图表不存在")
        ir = version_artifact(artifacts, job_id, version, "ir.json")
        original = artifacts.path(job_id, "original.pdf")
        key = (job_id, version)
        with self._index_lock:
            try:
                stat = ir.stat()
            except FileNotFoundError as exc:
                self._evict(key)
                raise CropMissing("版面版本不存在") from exc
            stamp = (stat.st_mtime_ns, stat.st_size)
            cached = self._index.get(key)
            if cached is None or cached[0] != stamp:
                self._evict(key)
                blocks = {
                    block.id: (block.page, block.bbox)
                    for block in load().blocks()
                    if block.type in MEDIA_TYPES and valid_box(block.bbox)
                }
                if len(blocks) <= _INDEX_BLOCKS:
                    while len(self._index) >= _INDEX_VERSIONS or self._index_size + len(blocks) > _INDEX_BLOCKS:
                        self._evict(next(iter(self._index)))
                    self._index[key] = stamp, blocks
                    self._index_size += len(blocks)
            else:
                self._index.move_to_end(key)
                blocks = cached[1]
            region = blocks.get(block_id)
        if region is None or not original.is_file():
            raise CropMissing("图表不存在")
        page, bbox = region
        output = ir.parent / "crops" / f"{block_id}.png"
        return CropSpec(original, page, bbox, output)

    def _evict(self, key: tuple[str, int]) -> None:
        item = self._index.pop(key, None)
        if item is not None:
            self._index_size -= len(item[1])

    def futures(self) -> list[Future[Path | None]]:
        with self._state:
            return list(self._flights.values())

    def _schedule(self, key: CropKey, spec: CropSpec, hold: Hold) -> Future[Path | None]:
        if self._stopping or self._http_waiters.get(key, 0) >= _MAX_WAITERS:
            raise _busy()
        future = self._flights.get(key)
        if future is None:
            if len(self._queue) >= _MAX_QUEUE + (self._active is None):
                raise _busy()
            access = ExitStack()
            if not access.enter_context(hold()):
                access.close()
                raise CropMissing("任务不存在")
            future = Future()
            self._flights[key] = future
            self._queue.append(_Flight(key, spec, future, time.monotonic() + self.wait_s, access))
            self._ensure_thread()
            self._state.notify()
        self._http_waiters[key] = self._http_waiters.get(key, 0) + 1
        return future

    async def get(self, key: CropKey, spec: CropSpec, hold: Hold) -> Path | None:
        with self._state:
            if spec.output.is_file():
                return spec.output
            future = self._schedule(key, spec, hold)
        wrapped = asyncio.wrap_future(future)
        wrapped.add_done_callback(lambda item: item.exception() if not item.cancelled() else None)
        try:
            return await asyncio.wait_for(asyncio.shield(wrapped), self.wait_s)
        except TimeoutError as exc:
            raise _busy() from exc
        finally:
            with self._state:
                count = self._http_waiters[key] - 1
                if count:
                    self._http_waiters[key] = count
                else:
                    self._http_waiters.pop(key)

    def for_export(self, key: CropKey, spec: CropSpec) -> Path | None:
        """调用方已持有本机重任务槽，磁盘与 HTTP 在途请求使用同一个键。"""
        for attempt in range(2):
            with self._state:
                if spec.output.is_file():
                    return spec.output
                future = self._flights.get(key)
                if future is None:
                    future = Future()
                    self._flights[key] = future
                    break
            try:
                return future.result(self.wait_s + self.dispatch_s)
            except CropBusy:
                # 排队过期的同键已释放，可以在现有本机槽内直接裁图。
                if attempt or self._stopping:
                    raise
            except TimeoutError as exc:
                raise _busy() from exc
        else:
            raise _busy()
        try:
            path = crop_to_path(spec)
        except BaseException as exc:
            with self._state:
                self._flights.pop(key)
                future.set_exception(exc)
            raise
        with self._state:
            self._flights.pop(key)
            future.set_result(path)
        return path

    def _ensure_thread(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._serve, name="pdftr-crop-dispatch", daemon=True)
            self._thread.start()

    def _next(self) -> _Flight | None:
        with self._state:
            self._state.wait_for(lambda: bool(self._queue) or self._stopping, timeout=self.idle_s)
            if self._queue:
                self._active = self._queue.popleft()
                return self._active
            return None

    def _serve(self) -> None:
        worker: _Worker | None = None
        try:
            while (flight := self._next()) is not None:
                result, error = None, None
                dispatched = False
                try:
                    if self._stopping or time.monotonic() >= flight.expires:
                        raise _busy()
                    if worker is None or not worker.process.is_alive():
                        if worker is not None:
                            worker.close()
                        worker = _Worker.spawn(self.idle_s)
                    dispatched = True
                    result = self._dispatch(worker, flight.spec)
                except CropBusy as exc:
                    error = exc
                    if dispatched and worker is not None:
                        worker.close(kill=True)
                        worker = None
                except Exception as exc:
                    log.warning("裁图进程异常（%s）", type(exc).__name__)
                    error = CropFailure("生成裁图失败")
                    if worker is not None:
                        worker.close(kill=True)
                        worker = None
                finally:
                    flight.access.close()
                    with self._state:
                        self._active = None
                        self._flights.pop(flight.key)
                        if error is None:
                            flight.future.set_result(result)
                        else:
                            flight.future.set_exception(error)
        finally:
            if worker is not None:
                worker.close()
            with self._state:
                self._thread = None
                if self._queue and not self._stopping:
                    self._ensure_thread()

    def _dispatch(self, worker: _Worker, spec: CropSpec) -> Path | None:
        deadline = time.monotonic() + self.dispatch_s
        spec.output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=spec.output.parent, prefix=".crop-", suffix=".part", delete=False) as file:
            temporary = Path(file.name)
        try:
            worker.connection.send((spec, temporary))
            while not self._stopping:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                if not worker.connection.poll(min(left, 0.1)):
                    continue
                result = worker.connection.recv()
                if result == "ready":
                    temporary.replace(spec.output)
                    return spec.output
                if result == "empty":
                    return None
                raise CropFailure("生成裁图失败")
            worker.close(kill=True)
            raise _busy()
        finally:
            temporary.unlink(missing_ok=True)

    def close(self) -> None:
        with self._state:
            self._stopping = True
            thread = self._thread
            self._state.notify_all()
        if thread is not None:
            thread.join()
