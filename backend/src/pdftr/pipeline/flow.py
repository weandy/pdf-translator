"""从同一次已发布快照组装逐段视图与重组导出。"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from pdftr.domain.ir import Document, OutlineItem, Segment
from pdftr.domain.job import Job, JobStatus, effective_published_pages
from pdftr.domain.reflow import FlowContent, FlowNode, MediaNode, PageGap, TextNode, reflow
from pdftr.rendering.flow_text import TEXT_PROTOCOL
from pdftr.rendering.links import VERSION as LINKS_VERSION
from pdftr.rendering.links import FlowLink, FlowTargets, PdfLink, locate_flow_links

EXPORT_CACHE_VERSION = 37
ExportFormat = Literal["pdf", "reflow_pdf", "markdown", "markdown_zip", "html"]


def snapshot(job: Job, segments: Sequence[Segment]) -> str:
    data = [
        EXPORT_CACHE_VERSION,
        LINKS_VERSION,
        TEXT_PROTOCOL,
        job.id,
        job.content_version,
        [
            (seg.id, seg.source, seg.target, seg.status.value, sorted(seg.formulas.items()))
            for seg in sorted(segments, key=lambda seg: seg.id)
        ],
    ]
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


@dataclass(slots=True)
class FlowView:
    content: FlowContent
    links: dict[str, list[FlowLink]]
    targets: FlowTargets

    def payload(self, job: Job, segments: Sequence[Segment], outline: Sequence[OutlineItem]) -> dict[str, object]:
        ids = set(self.content.block_nodes.values())
        outline_targets: list[str | None] = []
        for item in outline:
            direct = f"s-{item.segment_id}"
            outline_targets.append(direct if direct in ids else self.targets.resolve(item.page, item.top)[1])
        return {
            "content_version": job.content_version,
            "text_protocol": TEXT_PROTOCOL,
            "markdown_version": snapshot(job, segments) if job.status is JobStatus.DONE else None,
            "translated_pages": self.content.translated_pages,
            "front_matter": [self._node(node) for node in self.content.front_matter],
            "nodes": [self._node(node) for node in self.content.nodes],
            "outline_targets": outline_targets,
        }

    def _node(self, node: FlowNode) -> dict[str, object]:
        if isinstance(node, PageGap):
            return {"kind": "page_gap", "id": node.id, "page": node.page, "reason": node.reason}
        out: dict[str, object] = {"id": node.id, "page": node.block.page}
        if isinstance(node, MediaNode):
            out.update(
                kind="media", block_id=node.block.id, media_type=node.media_type, raw_text=node.raw_text,
                latex=node.latex, formula_number=node.formula_number,
                before=[self._node(child) for child in node.before], after=[self._node(child) for child in node.after],
            )  # fmt: skip
            return out
        assert isinstance(node, TextNode)
        links = self.links.get(node.id, ())
        keys = {link.side: link.render_key for link in links}
        out.update(role=node.role, level=node.level, source_render_key=keys.get("source"),
                   links=[asdict(link) for link in links])  # fmt: skip
        if node.segment is not None:
            out.update(kind="segment", segment_id=node.segment.id, target_render_key=keys.get("target"))
        else:
            out.update(kind="text", block_id=node.block.id, raw_text=node.raw_text, formulas=node.formulas)
        return out


def assemble_flow(job: Job, doc: Document, segments: list[Segment], raw: Sequence[PdfLink]) -> FlowView | None:
    if (flow := reflow(doc, segments, effective_published_pages(job), job.page_count)) is None:
        return None
    targets = FlowTargets(doc, flow)
    links = locate_flow_links(job.id, job.content_version, doc, flow, raw, targets=targets)
    return FlowView(flow, links, targets)
