"""在独立进程内串行裁图，每次请求完成后关闭原 PDF。"""

from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import Path

from pdftr.domain.geometry import Rect
from pdftr.rendering.artifacts import pdf_destination
from pdftr.rendering.background import crop_block_png


@dataclass(frozen=True, slots=True)
class CropSpec:
    original: Path
    page: int
    bbox: Rect
    output: Path


def crop_to_path(spec: CropSpec) -> Path | None:
    if not (png := crop_block_png(spec.original, spec.page, spec.bbox)):
        return None
    with pdf_destination(spec.output) as temp:
        temp.write_bytes(png)
    return spec.output


def worker_main(connection: Connection, idle_seconds: float) -> None:
    with connection:
        try:
            while connection.poll(idle_seconds):
                request = connection.recv()
                if request is None:
                    return
                spec, temporary = request
                try:
                    png = crop_block_png(spec.original, spec.page, spec.bbox)
                    if png:
                        temporary.write_bytes(png)
                    connection.send("ready" if png else "empty")
                except Exception:
                    # 异常只传回状态，原文件名和内部路径留在服务端。
                    connection.send("failed")
        except (EOFError, OSError):
            return
