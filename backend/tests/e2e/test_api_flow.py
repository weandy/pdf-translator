"""端到端：通过 HTTP 接口走完 上传 → 解析 → 融合 → 切分 → 术语 → 翻译 → 背景页，再编辑与重翻。

解析服务和大模型用假实现（不访问网络），PDF 按合成夹具的坐标现场生成。
"""

import asyncio
import base64
import io
import json
import logging
import os
import re
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from pdftr import cli
from pdftr.api.app import create_app
from pdftr.config import Settings
from pdftr.container import build_container
from pdftr.domain.layout import LayoutResult
from pdftr.domain.llm import ChatError, ChatOptions, ChatResult, ChatUsage
from pdftr.glossary import sources
from pdftr.glossary.matcher import TermMatcher
from pdftr.parsing.mineru_normalize import normalize
from pdftr.pipeline import usecases
from pdftr.pipeline.runner import load_context

FIXTURES = Path(__file__).parent.parent / "fixtures"
TEXTS = [
    (0, 52, 56, "A Synthetic Title"),
    (0, 52, 609, "Let"),
    (0, 124, 609, "f(x)"),
    (0, 154, 609, "be a function that"),
    (0, 312, 109, "continues in the next column"),
    (0, 52, 556, "Figure 1: A caption."),
    (0, 52, 362, "[1] Some reference."),
    (0, 52, 18, "Running header"),
    (0, 52, 755, "1 A footnote."),
    (1, 52, 69, "and ends on the next page."),
    (1, 52, 109, "A normal paragraph."),
]
HEADERS = {"X-LLM-Key": "test-key", "X-Parser-Key": "test-token", "X-LLM-Model": "deepseek-flash"}


def make_pdf() -> bytes:
    doc = pymupdf.open()
    for _ in range(2):
        doc.new_page(width=600, height=800)
    for page, x, y, text in TEXTS:
        doc[page].insert_text((x, y), text, fontsize=9, fontname="tiro")
    # 译文块里的页内跳转（要在译文里重新定位）与译文块外的网址（原位置保留）
    first = doc[0]
    first.insert_link({"kind": pymupdf.LINK_GOTO, "from": first.search_for("function")[0], "page": 1,
                       "to": pymupdf.Point(52, 40)})  # fmt: skip
    first.insert_link({"kind": pymupdf.LINK_URI, "from": first.search_for("Running header")[0],
                       "uri": "https://example.org/"})  # fmt: skip
    return doc.tobytes()


class FakeParser:
    name = "fake"
    is_cloud = True

    async def parse(self, pdf: Path, pages=None, raw_dir=None, on_progress=None) -> LayoutResult:
        if on_progress:
            on_progress("MinerU 正在解析，第 1/2 页", 0.5)
        return normalize(json.loads((FIXTURES / "mineru_layout_min.json").read_text(encoding="utf-8")))


class FakeChat:
    model = "deepseek-flash"
    fail = False

    async def complete(self, system: str, user: str, opts: ChatOptions) -> ChatResult:
        if FakeChat.fail:
            raise ChatError("翻译服务的 API Key 无效")
        if "抽取需要全文统一译法的专业术语" in user:
            return ChatResult(
                text="领域：测试\nfunction=函数", usage=ChatUsage(prompt_tokens=100, completion_tokens=40)
            )
        out = []
        for line in user.splitlines():
            if m := re.match(r"^(\d+)\|(.*)$", line):
                text = re.sub(r"<(m\d+)>.*?</\1>", r"<\1/>", m.group(2))
                tag = "精" if opts.thinking == "low" else "译"
                if "be a function that" in text:
                    suffix = "并在下一页结束。" if "ends on the next page" in text else "。"
                    text = "设 <m1/> 为 function，跨栏续接" + suffix
                out.append(f"{m.group(1)}|{tag}:{text}")
        return ChatResult(text="\n".join(out), usage=ChatUsage(prompt_tokens=100, completion_tokens=40))

    async def list_models(self) -> list[str]:
        if FakeChat.fail:
            raise ChatError("翻译服务的 API Key 无效")
        return ["deepseek-flash", "deepseek-v4-pro"]


def _client(data_dir: Path, font_dir: Path):
    FakeChat.fail = False
    settings = Settings(data_dir=data_dir, glossary_sources="", font_dir=font_dir)
    container = build_container(
        settings, {"parser_factory": lambda s, name: FakeParser(), "chat_factory": lambda s: FakeChat()}
    )
    return TestClient(create_app(container))


@pytest.fixture()
def client(tmp_path: Path):
    with _client(tmp_path, tmp_path / "fonts") as c:  # 不依赖本机是否下载了字体
        yield c


def _upload(client: TestClient, consent: bool = True, data: bytes | None = None, headers=HEADERS, options=None):
    options = json.dumps(options or {"cloud_consent": consent})
    files = {"file": ("paper.pdf", data if data is not None else make_pdf(), "application/pdf")}
    return client.post("/api/jobs", files=files, data={"options": options}, headers=headers)


def _wait(client: TestClient, job_id: str) -> dict:
    for _ in range(100):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.05)
    raise AssertionError("任务超时")


def test_full_flow(client: TestClient):
    r = _upload(client)
    assert r.status_code == 202, r.text
    job = _wait(client, r.json()["id"])
    assert job["status"] == "done", job
    assert job["page_count"] == 2 and job["cost_cny"] is not None

    # 进度事件：已完成的任务直接推送最终状态后结束
    with client.stream("GET", f"/api/jobs/{job['id']}/events") as s:
        body = "".join(s.iter_text())
    assert '"status":"done"' in body

    doc = client.get(f"/api/jobs/{job['id']}/document").json()
    assert doc["title"] == "A Synthetic Title"
    assert [p["index"] for p in doc["pages"]] == [0, 1]
    segs = {s["source"]: s for s in doc["segments"]}
    chain = segs["Let <m1/> be a function that continues in the next column and ends on the next page."]
    assert chain["block_ids"] == ["p0-b1", "p0-b2", "p1-b0"]
    assert chain["target"].startswith("译:") and chain["status"] == "done"
    assert chain["formulas"]["m1"]["latex"] == "f(x)" and chain["formulas"]["m1"]["page"] == 0
    assert len(chain["parts"]) == 3
    assert "[1] Some reference." not in segs  # 参考文献默认不翻

    # 背景页已生成，且译文块的文字被删掉、未翻译的保留
    pdf = client.get(f"/api/jobs/{job['id']}/files/background.pdf")
    assert pdf.status_code == 200
    with pymupdf.open(stream=pdf.content, filetype="pdf") as bg:
        text = bg[0].get_text()
    assert "be a function" not in text and "Some reference" in text and "Running header" in text
    assert client.get(f"/api/jobs/{job['id']}/files/original.pdf").status_code == 200
    assert client.get(f"/api/jobs/{job['id']}/files/secret.txt").status_code == 422

    # 编辑、重翻、公式裁剪图
    sid = chain["id"]
    edited = client.patch(f"/api/segments/{sid}", json={"target": "用户修改的译文 <m1/>"}).json()  # 公式要保留
    assert edited["status"] == "edited" and edited["target"] == "用户修改的译文 <m1/>"
    again = client.post(f"/api/segments/{sid}/retranslate", json={"quality": "careful"}, headers=HEADERS).json()
    assert again["target"].startswith("精:") and again["quality"] == "careful"
    png = client.get(f"/api/segments/{sid}/formulas/m1.png")
    assert png.status_code == 200 and png.content.startswith(b"\x89PNG")
    assert client.get(f"/api/segments/{sid}/formulas/m9.png").status_code == 404

    # 导出：纯译文 PDF 里是译文（含用户刚才的修改），双语对照页宽是原来的两倍
    mono = client.get(f"/api/jobs/{job['id']}/export", params={"mode": "mono"})
    assert (
        mono.status_code == 200
        and "filename*=UTF-8''A_Synthetic_Title_%E8%AF%91%E6%96%87.pdf" in mono.headers["content-disposition"]
    )
    with pymupdf.open(stream=mono.content, filetype="pdf") as pdf:
        text = "".join(str(p.get_text()) for p in pdf)
    assert "精:" in text and "译:A Synthetic Title" in text  # 假模型把原文加前缀当译文
    dual = client.get(f"/api/jobs/{job['id']}/export", params={"mode": "dual"})
    with pymupdf.open(stream=dual.content, filetype="pdf") as pdf:
        assert pdf[0].rect.width == 1200 and "be a function" in pdf[0].get_text()
        left = str(pdf[0].get_text(clip=pymupdf.Rect(0, 0, 600, 800)))
    assert "Let" in left and "精:" not in left  # 默认原文在左、译文在右
    dual_left = client.get(f"/api/jobs/{job['id']}/export", params={"mode": "dual", "side": "left"})
    with pymupdf.open(stream=dual_left.content, filetype="pdf") as pdf:
        assert "精:" in str(pdf[0].get_text(clip=pymupdf.Rect(0, 0, 600, 800)))

    # 不提供任务列表（防止公开部署时看到别人的任务）；可以删除自己的任务
    assert client.get("/api/jobs").status_code == 405
    assert client.delete(f"/api/jobs/{job['id']}").status_code == 204
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404
    assert client.delete(f"/api/jobs/{job['id']}").status_code == 404


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"consent": False}, "确认文件会上传"),
        ({"data": b"hello"}, "只支持 PDF"),
        ({"data": b"%PDF-1.4 broken"}, "无法打开"),
        ({"headers": {"X-Parser-Key": "t"}}, "API Key"),
    ],
)
def test_upload_rejected(client: TestClient, kwargs: dict, message: str):
    r = _upload(client, **kwargs)
    assert r.status_code == 400
    assert message in r.json()["detail"]


def test_chat_error_fails_job_and_retry_resumes(client: TestClient):
    FakeChat.fail = True
    job = _wait(client, _upload(client).json()["id"])
    assert job["status"] == "failed" and "API Key 无效" in job["error"]
    assert job["stage"] == "glossary"  # 解析、融合、切分已完成

    FakeChat.fail = False
    r = client.post(f"/api/jobs/{job['id']}/retry", headers=HEADERS)
    assert r.status_code == 202
    assert _wait(client, job["id"])["status"] == "done"


def test_expired_jobs_and_cache_are_purged(client: TestClient):
    pipeline = client.app.state.container.pipeline  # type: ignore[attr-defined]
    job = _wait(client, _upload(client).json()["id"])
    created = datetime.fromisoformat(job["created_at"])
    assert abs((datetime.fromisoformat(job["expires_at"]) - created) - timedelta(hours=24)) < timedelta(seconds=5)
    job_dir = pipeline.deps.artifacts.job_dir(job["id"])
    assert usecases.purge_expired(pipeline, 24) == 0  # 未到期

    later = datetime.now(UTC) + timedelta(hours=25)
    assert usecases.purge_expired(pipeline, 24, now=later) == 1
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404
    assert not job_dir.exists()


def test_old_jobs_without_expiry_get_a_grace_period(client: TestClient):
    pipeline = client.app.state.container.pipeline  # type: ignore[attr-defined]
    job_id = _wait(client, _upload(client).json()["id"])["id"]
    old = pipeline.deps.store.get_job(job_id)
    old.expires_at, old.created_at = None, datetime.now(UTC) - timedelta(days=3)  # 改成 24 小时保留之前的旧任务
    pipeline.deps.store.save_job(old)
    now = datetime.now(UTC)
    assert usecases.purge_expired(pipeline, 24, now=now) == 0  # 不立即删除
    expires = datetime.fromisoformat(client.get(f"/api/jobs/{job_id}").json()["expires_at"])
    assert abs(expires - (now + timedelta(hours=24))) < timedelta(seconds=5)  # 从现在起再保留 24 小时
    assert usecases.purge_expired(pipeline, 24, now=now + timedelta(hours=25)) == 1


def test_busy_server_rejects_uploads(client: TestClient):
    settings = client.app.state.container.settings  # type: ignore[attr-defined]
    settings.max_concurrent_jobs, settings.max_queued_jobs = 0, 0
    r = _upload(client)
    assert r.status_code == 503 and "正忙" in r.json()["detail"]

    settings.max_queued_jobs, settings.min_free_disk_mb = 10, 10**12
    r = _upload(client)
    assert r.status_code == 503 and "存储空间不足" in r.json()["detail"]


def test_meta(client: TestClient):
    cfg = client.get("/api/config").json()
    assert cfg["server_has_llm_key"] is False and cfg["max_pages"] == 200 and cfg["retention_hours"] == 24
    est = client.get("/api/estimate", params={"pages": 15}).json()
    assert est["pages"] == 15 and 0 < est["cny_low"] <= est["cny_high"] < 0.2
    assert client.get("/api/jobs/0123456789abcdef").status_code == 404
    # 阅读器字体：未安装时 404（前端退回系统字体）；不在白名单里的文件名不接受
    assert client.get("/api/fonts/NotoSerifSC-Regular.woff2").status_code == 404
    assert client.get("/api/fonts/..%2Fapp.db").status_code in (404, 422)


FONT_DIR = Path(__file__).parents[2] / "fonts"


@pytest.mark.skipif(not (FONT_DIR / "NotoSerifSC-Regular.ttf").exists(), reason="需要先运行 scripts/fetch_fonts.py")
def test_export_uses_gbt_fonts(tmp_path: Path):
    """装了字体时用 Tinos 排西文（假模型的译文是英文加前缀），复制出来的空格是普通空格，字体接口可用。"""
    with _client(tmp_path, FONT_DIR) as client:
        job = _wait(client, _upload(client).json()["id"])
        data = client.get(f"/api/jobs/{job['id']}/export", params={"mode": "mono"}).content
        assert client.get("/api/fonts/NotoSerifSC-Regular.woff2").status_code == 200
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        fonts = {str(f[3]) for p in pdf for f in p.get_fonts()}
        text = "".join(str(p.get_text()) for p in pdf)
    assert any("Tinos" in f for f in fonts)
    assert "\xa0" not in text and "A normal paragraph." in text


def test_paddle_parser_requires_its_own_token(client: TestClient):
    options = json.dumps({"cloud_consent": True, "parser": "paddleocr-vl"})
    files = {"file": ("paper.pdf", make_pdf(), "application/pdf")}
    r = client.post("/api/jobs", files=files, data={"options": options}, headers=HEADERS)
    assert r.status_code == 400 and "PaddleOCR Token" in r.json()["detail"]
    r = client.post("/api/jobs", files=files, data={"options": options}, headers={**HEADERS, "X-Paddle-Key": "pt"})
    assert r.status_code == 202 and r.json()["options"]["parser"] == "paddleocr-vl"


def keep(seg: dict, text: str) -> str:
    """手动修改的译文要保留原段落的每个公式占位符。"""
    return text + "".join(f" <{k}/>" for k in seg["formulas"])


def test_revisions_record_manual_changes_and_revert_per_step(client: TestClient):
    job = _wait(client, _upload(client).json()["id"])
    segs = client.get(f"/api/jobs/{job['id']}/document").json()["segments"]
    a, b = segs[0], segs[1]
    client.patch(f"/api/segments/{a['id']}", json={"target": keep(a, "第一次修改")})
    client.patch(f"/api/segments/{b['id']}", json={"target": keep(b, "另一段的修改")})
    client.post(f"/api/segments/{a['id']}/retranslate", json={"quality": "careful"}, headers=HEADERS)
    client.patch(f"/api/segments/{a['id']}", json={"target": keep(a, "第二次修改")})
    revs = client.get(f"/api/jobs/{job['id']}/revisions").json()
    assert [r["action"] for r in revs] == ["edit", "edit", "careful", "edit"]
    assert revs[0]["before"] == a["target"] and revs[0]["after"] == keep(a, "第一次修改")

    # 撤回 a 的第一步：a 回到机器译文，a 之后的两步一并作废；b 不受影响
    seg = client.post(f"/api/segments/revisions/{revs[0]['id']}/revert").json()
    assert seg["target"] == a["target"] and seg["status"] == "done"
    revs = client.get(f"/api/jobs/{job['id']}/revisions").json()
    undo = revs[-1]
    assert undo["action"] == "revert" and undo["reverts"] == revs[0]["id"] and undo["before"] == keep(a, "第二次修改")
    assert [r["reverted_by"] for r in revs[:4]] == [undo["id"], None, undo["id"], undo["id"]]
    doc = client.get(f"/api/jobs/{job['id']}/document").json()
    assert {s["id"]: s["target"] for s in doc["segments"]}[b["id"]] == keep(b, "另一段的修改")

    # 已撤回的步骤不能再撤回；撤回 b 的那一步后 b 也回到机器译文
    assert client.post(f"/api/segments/revisions/{revs[0]['id']}/revert").status_code == 400
    assert client.post(f"/api/segments/revisions/{revs[1]['id']}/revert").json()["target"] == b["target"]
    assert client.post("/api/segments/revisions/99999/revert").status_code == 404
    client.delete(f"/api/jobs/{job['id']}")
    assert client.get(f"/api/jobs/{job['id']}/revisions").status_code == 404


def test_llm_models_and_check(client: TestClient):
    assert client.get("/api/llm/models", headers=HEADERS).json() == {"models": ["deepseek-flash", "deepseek-v4-pro"]}
    ok = client.post("/api/llm/check", headers=HEADERS).json()
    assert ok["ok"] and ok["model"] == "deepseek-flash" and ok["latency_ms"] >= 0
    FakeChat.fail = True
    bad = client.post("/api/llm/check", headers=HEADERS).json()
    assert not bad["ok"] and "Key 无效" in bad["detail"]
    assert client.get("/api/llm/models", headers=HEADERS).status_code == 502


def test_shared_llm_key_only_goes_to_configured_service(tmp_path: Path):
    from pdftr.container import Container

    c = Container(settings=Settings(data_dir=tmp_path, llm_api_key="shared"), pipeline=None)  # type: ignore[arg-type]
    kw = {"api_key": None, "model": None, "parser_token": None}
    assert c.secrets(base_url=None, **kw).llm_api_key == "shared"
    assert c.secrets(base_url="https://api.deepseek.com/", **kw).llm_api_key == "shared"
    # 改了接口地址或协议就不再带上部署者的 Key，防止被转发到别人的服务器
    assert c.secrets(base_url="https://evil.example/v1", **kw).llm_api_key == ""
    assert c.secrets(base_url=None, protocol="anthropic", **kw).llm_api_key == ""
    assert (
        c.secrets(base_url="https://evil.example/v1", api_key="mine", model=None, parser_token=None).llm_api_key
        == "mine"
    )


def test_user_terms_reach_the_prompt_and_glossary_upload(client: TestClient):
    seen: list[str] = []
    original = FakeChat.complete

    async def spy(self, system: str, user: str, opts: ChatOptions) -> ChatResult:
        seen.append(system + "\n" + user)
        return await original(self, system, user, opts)

    FakeChat.complete = spy  # type: ignore[method-assign]
    try:
        r = _upload(client, options={"cloud_consent": True, "user_terms": {"function": "映射", "next page": "下一页"}})
        job = _wait(client, r.json()["id"])
        assert job["options"]["user_terms"]["function"] == "映射"
        prompts = "\n".join(seen)
        # 自动抽取出的 function=函数 被用户的译法覆盖，额外术语绑定到命中的段号。
        assert "function=映射" in prompts and "function=函数" not in prompts
        assert re.search(r"^第\d+段用户术语（统一使用）：next page=下一页$", prompts, re.M)

        # 重翻时用浏览器里最新的术语库
        seg = client.get(f"/api/jobs/{job['id']}/document").json()["segments"][1]
        seen.clear()
        client.post(f"/api/segments/{seg['id']}/retranslate", headers=HEADERS,
                    json={"quality": "default", "user_terms": {"function": "功能"}})  # fmt: skip
        assert "function=功能" in "\n".join(seen)
    finally:
        FakeChat.complete = original  # type: ignore[method-assign]

    files = {"file": ("terms.csv", "英文,中文\ndropout,随机失活\n".encode(), "text/csv")}
    got = client.post("/api/glossary/parse", files=files, headers=HEADERS).json()
    assert got["method"] == "rule" and got["entries"] == [{"source": "dropout", "target": "随机失活", "note": ""}]
    big = {"file": ("big.txt", b"x" * (2 * 1024 * 1024 + 10), "text/plain")}
    assert client.post("/api/glossary/parse", files=big, headers=HEADERS).status_code == 400


def test_cost_includes_term_extraction_and_retranslation(client: TestClient):
    job = _wait(client, _upload(client).json()["id"])
    segs = client.get(f"/api/jobs/{job['id']}/document").json()["segments"]
    # 假模型每次请求 100 个输入 token、40 个输出 token；术语抽取那一次也计入
    per_request = (100 * 1.0 + 40 * 4.0) / 1e6  # 空闲时段单价；高峰时段翻倍
    assert job["cost_cny"] >= 2 * per_request - 1e-12
    client.post(f"/api/segments/{segs[0]['id']}/retranslate", json={"quality": "default"}, headers=HEADERS)
    after = client.get(f"/api/jobs/{job['id']}").json()["cost_cny"]
    assert after > job["cost_cny"]  # 重翻的费用也计入


def test_links_survive_translation(client: TestClient):
    job = _wait(client, _upload(client).json()["id"])
    links = client.get(f"/api/jobs/{job['id']}/document").json()["links"]
    inner = next(x for x in links if x["block_id"])
    outer = next(x for x in links if x["uri"])
    # 正文里的跳转：在译文里找到 function（段落跨三块，按译文长度拆开后它落在相邻一块）
    # 页眉的网址在译文块外，原位置不变
    assert inner["block_id"] in ("p0-b1", "p0-b2") and inner["text"] == "function" and inner["dest_page"] == 1
    assert abs(inner["dest_top"] - 40) < 1  # 目标点 y=40（MuPDF 左上原点坐标）→ 离页顶 40
    assert outer["block_id"] is None and outer["uri"] == "https://example.org/"

    mono = client.get(f"/api/jobs/{job['id']}/export", params={"mode": "mono"})
    with pymupdf.open(stream=mono.content, filetype="pdf") as pdf:
        got = pdf[0].get_links()
        jumps = [x for x in got if x["kind"] == pymupdf.LINK_GOTO]
        assert len(jumps) == 1  # 原位置的旧链接不残留
        jump = jumps[0]
        assert "function" in pdf[0].get_textbox(jump["from"]) and jump["page"] == 1 and abs(jump["to"].y - 40) < 1
        assert any(x.get("uri") == "https://example.org/" for x in got)
    dual = client.get(f"/api/jobs/{job['id']}/export", params={"mode": "dual"})
    with pymupdf.open(stream=dual.content, filetype="pdf") as pdf:
        jumps = [x for x in pdf[0].get_links() if x["kind"] == pymupdf.LINK_GOTO]
        # 两半各一个，跳转目标落在同一半
        assert sorted(x["from"].x0 >= 600 for x in jumps) == [False, True]
        assert all((x["from"].x0 >= 600) == (x["to"].x >= 600) for x in jumps)


def test_batch_parses_in_parallel_and_translates_one_by_one(client: TestClient):
    pipeline = client.app.state.container.pipeline  # type: ignore[attr-defined]
    active = {"parse": 0, "translate": 0}
    peak = {"parse": 0, "translate": 0}
    messages: list[str] = []

    def track(stage: str, original):
        async def wrapped(job, secrets):
            active[stage] += 1
            peak[stage] = max(peak[stage], active[stage])
            await asyncio.sleep(0.3)  # 让几篇任务在这一阶段重叠
            try:
                return await original(job, secrets)
            finally:
                active[stage] -= 1

        return wrapped

    pipeline._parse = track("parse", pipeline._parse)
    pipeline._translate = track("translate", pipeline._translate)
    publish = pipeline.deps.events.publish
    pipeline.deps.events.publish = lambda job: (messages.append(job.message), publish(job))[1]

    ids = [_upload(client).json()["id"] for _ in range(3)]
    jobs = [_wait(client, i) for i in ids]
    assert all(j["status"] == "done" for j in jobs)
    assert peak["parse"] >= 2 and peak["translate"] == 1  # 解析同时进行，翻译一篇接一篇
    assert any(m.startswith("等待翻译，前面还有") for m in messages)
    assert all(j["message"].startswith("已翻译") for j in jobs)  # 排队说明不会留成最终消息


def test_cancel_running_and_queued_jobs_then_resume(client: TestClient):
    pipeline = client.app.state.container.pipeline  # type: ignore[attr-defined]
    original = pipeline._parse

    async def slow(job, secrets):
        await asyncio.sleep(0.6)
        return await original(job, secrets)

    pipeline._parse = slow
    pipeline._slots["parse"] = type(pipeline._slots["parse"])(1, lambda n: f"排队等待解析，排在第 {n} 位")
    running, queued, behind = (_upload(client).json()["id"] for _ in range(3))
    time.sleep(0.2)
    assert client.get(f"/api/jobs/{queued}").json()["message"] == "排队等待解析，排在第 1 位"
    assert client.post(f"/api/jobs/{queued}/cancel").status_code == 202
    assert client.post(f"/api/jobs/{running}/cancel").status_code == 202
    time.sleep(0.2)
    for job_id in (running, queued):
        job = client.get(f"/api/jobs/{job_id}").json()
        assert job["status"] == "cancelled" and job["message"] == "已取消"
    assert _wait(client, behind)["status"] == "done"  # 队伍前进，后面的任务照常完成
    assert client.post(f"/api/jobs/{behind}/cancel").status_code == 400  # 已完成的不能取消

    # 已取消的任务可以从中断处重新开始，也可以删除
    pipeline._parse = original
    assert client.post(f"/api/jobs/{running}/retry", headers=HEADERS).status_code == 202
    assert _wait(client, running)["status"] == "done"
    assert client.delete(f"/api/jobs/{queued}").status_code == 204


def test_shutdown_cancellation_is_not_reported_as_user_cancel(client: TestClient):
    pipeline = client.app.state.container.pipeline  # type: ignore[attr-defined]
    original = pipeline._parse

    async def slow(job, secrets):
        await asyncio.sleep(1)
        return await original(job, secrets)

    pipeline._parse = slow
    job_id = _upload(client).json()["id"]
    time.sleep(0.2)
    task = pipeline._tasks[job_id]
    task.get_loop().call_soon_threadsafe(task.cancel)  # 服务停止时的取消：不经过 Pipeline.cancel
    time.sleep(0.3)
    # 不标成“已取消”：保持进行中，下次启动时由中断恢复标记为失败、可重试
    assert client.get(f"/api/jobs/{job_id}").json()["status"] == "running"
    assert pipeline.cancel("0000000000000000") is False  # 没有这个任务


def test_parse_retries_network_errors_but_not_bad_tokens(tmp_path: Path):
    from pdftr.parsing.port import ParseError

    calls = {"n": 0}
    messages: list[str] = []

    class Flaky(FakeParser):
        def __init__(self, retryable: bool) -> None:
            self.retryable = retryable

        async def parse(self, pdf, pages=None, raw_dir=None, on_progress=None):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise ParseError("连接 MinerU 云端超时", retryable=self.retryable)
            return await super().parse(pdf, pages, raw_dir, on_progress)

    for retryable, status, expected_calls in ((True, "done", 3), (False, "failed", 1)):
        calls["n"] = 0
        settings = Settings(data_dir=tmp_path / str(retryable), glossary_sources="", font_dir=tmp_path / "fonts")
        container = build_container(settings, {
            "parser_factory": lambda s, n, r=retryable: Flaky(r), "chat_factory": lambda s: FakeChat(),
            "parse_retry_delays": (0.01, 0.01),
        })  # fmt: skip
        publish = container.pipeline.deps.events.publish
        container.pipeline.deps.events.publish = lambda job, p=publish: (messages.append(job.message), p(job))[1]
        with TestClient(create_app(container)) as c:
            job = _wait(c, _upload(c).json()["id"])
        assert job["status"] == status and calls["n"] == expected_calls
    assert any(m.startswith("网络不稳定，0 秒后自动重试（第 1/2 次）") for m in messages)


def test_unexpected_errors_name_the_stage(client: TestClient):
    pipeline = client.app.state.container.pipeline  # type: ignore[attr-defined]

    async def boom(job, secrets):
        raise RuntimeError("bug")

    pipeline._glossary = boom
    job = _wait(client, _upload(client).json()["id"])
    assert job["status"] == "failed" and "意外错误（抽取术语）" in job["error"] and "重试" in job["error"]


def test_translate_selected_pages_only(client: TestClient):
    job = _wait(client, _upload(client, options={"cloud_consent": True, "pages": [1]}).json()["id"])
    assert job["status"] == "done" and job["options"]["pages"] == [1]
    segs = client.get(f"/api/jobs/{job['id']}/document").json()["segments"]
    assert segs and all(all(b.startswith("p1-") for b in s["block_ids"]) for s in segs)  # 只有第 2 页
    bad = _upload(client, options={"cloud_consent": True, "pages": [5]})
    assert bad.status_code == 400 and "共 2 页" in bad.json()["detail"]


def test_manual_edit_must_keep_every_formula(client: TestClient):
    job = _wait(client, _upload(client).json()["id"])
    seg = next(s for s in client.get(f"/api/jobs/{job['id']}/document").json()["segments"] if s["formulas"])
    lost = client.patch(f"/api/segments/{seg['id']}", json={"target": "公式被删掉了"})
    assert lost.status_code == 400 and "少了公式 1" in lost.json()["detail"]
    twice = client.patch(f"/api/segments/{seg['id']}", json={"target": "<m1/> 重复 <m1/>"})
    assert twice.status_code == 400 and "出现了 2 次" in twice.json()["detail"]
    ok = client.patch(f"/api/segments/{seg['id']}", json={"target": "设 <m1/> 为函数"})
    assert ok.status_code == 200 and ok.json()["status"] == "edited"


def test_export_is_cached_resumable_and_refreshed_after_edits(client: TestClient):
    job = _wait(client, _upload(client).json()["id"])
    url = f"/api/jobs/{job['id']}/export"
    mode = {"mode": "mono"}
    prepared = client.post(f"{url}/prepare", params=mode)
    assert prepared.status_code == 200
    prepared_body = prepared.json()
    snapshot_url = prepared_body["download_url"]
    assert re.fullmatch(rf"{re.escape(url)}\?mode=mono&side=right&snapshot=[0-9a-f]{{16}}", snapshot_url)
    assert prepared_body["overflow_pages"] == []
    full = client.get(snapshot_url)
    assert full.status_code == 200 and full.headers["accept-ranges"] == "bytes"
    assert len(full.content) == prepared_body["size_bytes"] and full.content.startswith(b"%PDF")
    part = client.get(snapshot_url, headers={"Range": "bytes=0-99"})
    assert part.status_code == 206 and part.content == full.content[:100]
    assert part.headers["content-range"] == f"bytes 0-99/{len(full.content)}"
    assert client.get(url, params=mode).content == full.content
    assert client.get(url, params={**mode, "snapshot": "0" * 16}).status_code == 404
    exports = client.app.state.container.pipeline.deps.artifacts.job_dir(job["id"]) / "exports"  # type: ignore[attr-defined]
    (previous,) = exports.glob("mono-right-*.pdf")

    segs = client.get(f"/api/jobs/{job['id']}/document").json()["segments"]
    seg = next(s for s in segs if s["source"] == "Figure 1: A caption.")
    # 图注下方紧邻正文，长译文用完可借的空白后必须截断。
    edited = client.patch(
        f"/api/segments/{seg['id']}", json={"target": "导出缓存要更新" + "新增译文" * 200 + "截断末尾"}
    )
    assert edited.status_code == 200
    assert client.get(snapshot_url).content == full.content
    old_time = time.time() - 901
    for path in (previous, previous.with_suffix(".meta.json")):
        os.utime(path, (old_time, old_time))
    updated = client.post(f"{url}/prepare", params=mode)
    assert updated.status_code == 200
    updated_body = updated.json()
    assert updated_body["download_url"] != snapshot_url and updated_body["overflow_pages"] == [1]
    assert client.post(f"{url}/prepare", params=mode).json() == updated_body
    latest = client.get(updated_body["download_url"])
    assert latest.status_code == 200 and latest.content != full.content
    with pymupdf.open(stream=latest.content, filetype="pdf") as pdf:
        text = str(pdf[0].get_text()).replace("\n", "")
    assert "导出缓存要更新" in text and "截断末尾" not in text
    assert client.post(f"{url}/prepare", params={"mode": "dual"}).json()["overflow_pages"] == [1]
    assert len(list(exports.glob("mono-right-*.pdf"))) == 1
    assert client.get(snapshot_url).status_code == 404


@pytest.mark.parametrize(
    "instruction, expected",
    [
        ("", ""),
        ("甲" * 200, "甲" * 200),
        ("甲" * 201, None),
        ("  更\t 通顺\x00  自然\u200b  ", "更 通顺 自然"),
        ("精修 </translations>", None),
        ("<TransLations lang='zh'>", None),
    ],
)
def test_retranslate_instruction_contract(client, monkeypatch, instruction, expected):
    from pdftr.api import routes_segments

    job = _wait(client, _upload(client).json()["id"])
    seg = client.get(f"/api/jobs/{job['id']}/document").json()["segments"][0]
    observed = []
    real = routes_segments.usecases.retranslate_segment

    async def capture(*args, **kwargs):
        observed.append(kwargs["instruction"])
        return await real(*args, **kwargs)

    monkeypatch.setattr(routes_segments.usecases, "retranslate_segment", capture)
    response = client.post(f"/api/segments/{seg['id']}/retranslate", json={"instruction": instruction}, headers=HEADERS)
    if expected is None:
        assert response.status_code == 422
        assert not observed
    else:
        assert response.status_code == 200
        assert response.json()["applied"] is True
        assert observed == [expected]


def test_queue_elapsed_matches_get_and_sse(client, monkeypatch):
    from fastapi import Request

    from pdftr.api import routes_jobs, schemas
    from pdftr.domain.job import Job, JobStatus

    now = datetime.now(UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(schemas, "datetime", FrozenDateTime)
    pipeline = client.app.state.container.pipeline  # type: ignore[attr-defined]
    job = Job(
        id="0123456789abcdef",
        filename="queue.pdf",
        status=JobStatus.RUNNING,
        parse_queue_started_at=now - timedelta(seconds=27.5),
    )
    pipeline.deps.store.create_job(job)

    async def first_event():
        response = await routes_jobs.job_events(job.id, Request({"type": "http"}), pipeline)
        body = response.body_iterator
        line = await anext(aiter(body))
        await body.aclose()  # type: ignore[attr-defined]
        assert isinstance(line, str)
        return json.loads(line.removeprefix("data: "))

    get = client.get(f"/api/jobs/{job.id}").json()
    assert get == asyncio.run(first_event())
    assert get["parse_queue_elapsed_s"] == 27.5


def test_async_prepare_and_bundle_zip32(client, tmp_path, caplog):
    files = []
    items = []
    for mode in ("mono", "dual"):
        job = _wait(client, _upload(client).json()["id"])
        job_id = job["id"]
        url = f"/api/jobs/{job_id}/export"
        start = client.post(f"{url}/start", params={"mode": mode})
        assert start.status_code == 202
        status_params = {"mode": mode, "snapshot": start.json()["snapshot"]}
        ready = start.json()
        assert ready["status"] == "preparing"
        for _ in range(80):
            ready = client.get(f"{url}/status", params=status_params).json()
            if ready["status"] != "preparing":
                break
            time.sleep(0.05)
        assert ready["status"] == "ready", ready
        hit = client.post(f"{url}/start", params={"mode": mode})
        assert hit.status_code == 200 and hit.json() == ready
        files.append(client.get(ready["download_url"]).content)
        items.append({"job_id": job_id, **status_params})

    old = next((tmp_path / "jobs" / items[0]["job_id"] / "exports").glob("*.meta.json"))
    old.write_text(json.dumps({"v": usecases.EXPORT_CACHE_VERSION, "overflow_pages": []}), encoding="utf-8")
    issue = client.post("/api/exports/bundle", json={"items": items})
    assert issue.status_code == 200 and issue.headers["cache-control"] == "no-store"
    bundle = issue.json()
    assert bundle["expires_in_s"] == 180 and bundle["item_count"] == 2
    token = bundle["download_url"].rsplit("/", 1)[-1]
    assert len(base64.urlsafe_b64decode(token)) == 24
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d', "local", "GET", bundle["download_url"], "1.1", 200
        )
    assert token not in caplog.text and "[redacted]" in caplog.text

    response = client.get(bundle["download_url"])
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["cache-control"] == "no-store"
    assert int(response.headers["content-length"]) == bundle["size_bytes"] == len(response.content)
    assert client.get(bundle["download_url"]).status_code == 404
    # 保存独立的实测样本，供 Windows Expand-Archive 验证与原始 PDF 逐字节比对。
    (tmp_path / "translations.zip").write_bytes(response.content)
    originals = tmp_path / "originals"
    originals.mkdir()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        assert b"PK\\x06\\x06" not in response.content
        for entry, expected in zip(archive.infolist(), files, strict=True):
            assert entry.compress_type == zipfile.ZIP_STORED and entry.flag_bits == 0x0800
            assert entry.create_version == entry.extract_version == 20 and not entry.extra
            assert archive.read(entry) == expected
            (originals / entry.filename).write_bytes(expected)
    assert json.loads(old.read_text(encoding="utf-8"))["crc32"] >= 0

    second = client.post("/api/exports/bundle", json={"items": items}).json()
    old.unlink()
    stale = client.get(second["download_url"])
    assert stale.status_code == 409 and stale.json()["stale_indexes"] == [0]
    assert client.post("/api/exports/bundle", json={"items": items}).json()["stale_indexes"] == [0]
    third = client.post("/api/exports/bundle", json={"items": items[1:]}).json()
    assert client.delete(f"/api/jobs/{items[1]['job_id']}").status_code == 204
    assert client.get(third["download_url"]).status_code == 404


def test_job_terms_and_batch_retranslate(client: TestClient):
    terms = {"function": "映射", "normal paragraph": "normal paragraph"}
    job = _wait(client, _upload(client, options={"cloud_consent": True, "user_terms": terms}).json()["id"])
    uses = {u["source"]: u for u in client.get(f"/api/jobs/{job['id']}/terms").json()}
    fn, normal = uses["function"], uses["normal paragraph"]
    assert fn["origin"] == "user" and len(fn["segment_ids"]) == 1 and len(normal["segment_ids"]) == 1

    ids = fn["segment_ids"] + normal["segment_ids"]
    r = client.post(f"/api/jobs/{job['id']}/retranslate", json={"segment_ids": ids}, headers=HEADERS)
    assert r.status_code == 200 and [s["id"] for s in r.json()] == ids
    revs = client.get(f"/api/jobs/{job['id']}/revisions").json()
    assert sorted(x["segment_id"] for x in revs if x["action"] == "retranslate") == sorted(ids)  # 每段可撤回
    too_many = {"segment_ids": [ids[0]] * 21}
    assert client.post(f"/api/jobs/{job['id']}/retranslate", json=too_many, headers=HEADERS).status_code == 422


def test_selected_content_pages_missing_layout_are_reported(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    original_parse = FakeParser.parse

    async def only_first(self, pdf, pages=None, raw_dir=None, on_progress=None):
        layout = await original_parse(self, pdf, pages, raw_dir, on_progress)
        return layout.model_copy(update={"pages": layout.pages[:1]})

    monkeypatch.setattr(FakeParser, "parse", only_first)
    with pymupdf.open(stream=make_pdf(), filetype="pdf") as pdf, pymupdf.open() as image:
        picture = image.new_page(width=40, height=30)
        picture.draw_rect(picture.rect, fill=(0, 0, 0))
        pix = picture.get_pixmap()
        pdf.new_page(width=600, height=800).insert_image(pymupdf.Rect(35, 40, 75, 70), pixmap=pix)
        pdf.new_page(width=600, height=800).insert_text((50, 50), "   ")
        pdf.new_page(width=600, height=800).insert_text((50, 50), "Unselected content")
        data = pdf.tobytes()

    upload = _upload(client, data=data, options={"cloud_consent": True, "pages": [0, 1, 2, 3]})
    assert upload.status_code == 202
    job = _wait(client, upload.json()["id"])
    assert job["status"] == "done", job
    assert "第 2、3 页未返回版面解析结果" in job["message"]
    doc = client.get(f"/api/jobs/{job['id']}/document").json()
    assert [page["missing_layout"] for page in doc["pages"]] == [False, True, True, False, False]


@pytest.mark.parametrize("model_state", ["启用", "停用", None], ids=["enabled", "disabled", "missing"])
def test_glossary_selection_matches_runner_retranslation_panel_and_cli(tmp_path, monkeypatch, model_state):
    use_library = model_state == "启用"
    library = {"paragraph": "篇章", "next column": "下一栏"}
    seen: list[tuple[str, str]] = []

    class TermChat(FakeChat):
        async def complete(self, system, user, opts):
            if "抽取需要全文统一译法的专业术语" in user:
                gate = f"AI公共词库：{model_state}\n" if model_state is not None else ""
                return ChatResult(text=f"领域：自然语言处理\n{gate}function=函数\nnormal paragraph=常规段落")
            seen.append((system, user))
            return await super().complete(system, user, opts)

    def check_prompts(function: str):
        system = "\n".join(s for s, _ in seen)
        user = "\n".join(u for _, u in seen)
        assert f"function={function}" in system and "normal paragraph=常规段落" in system
        assert "paragraph=篇章" not in user
        assert ("参考词库" in user) is use_library
        assert ("next column=下一栏" in user) is use_library
        seen.clear()

    settings = Settings(data_dir=tmp_path / "api", glossary_sources="", font_dir=tmp_path / "fonts")
    container = build_container(settings, {
        "parser_factory": lambda *_: FakeParser(), "chat_factory": lambda _: TermChat(),
        "term_matcher": lambda: TermMatcher(library),
    })  # fmt: skip
    with TestClient(create_app(container)) as client:
        upload = _upload(client, options={
            "cloud_consent": True, "user_terms": {"Function": "映射", "next page": "续页"},
        })  # fmt: skip
        job_id = upload.json()["id"]
        job = _wait(client, job_id)
        assert job["status"] == "done", job
        assert any(
            (scope := re.search(r"^第(\d+)段用户术语（统一使用）：next page=续页$", user, re.M))
            and f"{scope[1]}|Let " in user
            for _, user in seen
        )
        check_prompts("映射")
        artifact = container.pipeline.deps.artifacts.path(job_id, "glossary.json")
        assert json.loads(artifact.read_text(encoding="utf-8"))["use_library"] is use_library
        uses = client.get(f"/api/jobs/{job_id}/terms").json()
        by_source = {u["source"].casefold(): u for u in uses}
        assert by_source["function"]["target"] == "映射" and by_source["function"]["origin"] == "user"
        assert by_source["normal paragraph"]["origin"] == "paper"
        assert "paragraph" not in by_source
        assert ("next column" in by_source) is use_library
        segment_ids = by_source["function"]["segment_ids"] + by_source["normal paragraph"]["segment_ids"]
        returned = client.post(
            f"/api/jobs/{job_id}/retranslate",
            json={"segment_ids": segment_ids, "user_terms": {"Function": "函数对象"}},
            headers=HEADERS,
        )
        assert returned.status_code == 200
        check_prompts("函数对象")
        if use_library:
            artifact.write_text(
                json.dumps({"domain": "自然语言处理", "terms": {"normal paragraph": "常规段落"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            legacy = client.get(f"/api/jobs/{job_id}/terms").json()
            assert {row["source"].casefold() for row in legacy} == {"function", "next page", "normal paragraph"}
            context, selection = load_context(container.pipeline.deps, job_id, {"next page": "续页"})
            assert context.title == "A Synthetic Title" and context.domain == "自然语言处理"
            assert selection.match_paper("normal paragraph") == {"normal paragraph": "常规段落"}
            artifact.rename(tmp_path / "legacy-glossary.json")
            missing = client.get(f"/api/jobs/{job_id}/terms").json()
            assert {row["source"].casefold() for row in missing} == {"function", "next page"}
            context, selection = load_context(container.pipeline.deps, job_id, {"next page": "续页"})
            assert context.title == "A Synthetic Title" and selection.library_size == 0

    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(make_pdf())
    monkeypatch.setattr(
        cli, "Settings", lambda: Settings(data_dir=tmp_path, glossary_sources="", llm_protocol="openai")
    )
    monkeypatch.setattr(cli, "OpenAICompatChat", lambda **_: TermChat())
    loaded = []

    def offline(*_args):
        loaded.append(True)
        return library, []

    monkeypatch.setattr(sources, "load_all", offline)
    cli.main(["translate", str(pdf), str(FIXTURES / "mineru_layout_min.json")])
    check_prompts("函数")
    assert bool(loaded) is use_library


def test_layout_cache_reuses_full_document_and_lifecycles(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from pdftr.parsing.mineru_plan import preview_requested_pages
    from pdftr.pipeline import runner
    from pdftr.storage.metadata_backup import export_metadata

    calls = []
    configuration = "model=vlm|lang=en|formula=1|table=1"

    class Cacheable(FakeParser):
        @property
        def cache_config_sig(self):
            return configuration

        async def parse(self, pdf, pages=None, raw_dir=None, on_progress=None):
            assert raw_dir is None
            planned = preview_requested_pages(pdf, pages)
            calls.append(planned)
            result = await super().parse(pdf, pages, raw_dir, on_progress)
            page = result.pages[1]
            result.pages.extend(page.model_copy(update={"index": i}) for i in range(2, 16))
            if planned is not None:
                result.requested_pages = list(planned)
                result.pages = [p for p in result.pages if p.index in planned]
            return result

    with pymupdf.open(stream=make_pdf(), filetype="pdf") as doc:
        for _ in range(14):
            page = doc.new_page(width=600, height=800)
            page.insert_text((52, 109), "A normal paragraph.", fontsize=9, fontname="tiro")
        pdf_data = doc.tobytes()

    container = build_container(
        Settings(data_dir=tmp_path, glossary_sources="", font_dir=tmp_path / "fonts", min_free_disk_mb=0),
        {"parser_factory": lambda *_: Cacheable(), "chat_factory": lambda *_: FakeChat()},
    )
    partial = list(range(9, 15))
    other = list(range(8, 14))

    with TestClient(create_app(container)) as client:
        jobs = []

        def run(pages=None, headers=HEADERS):
            response = _upload(client, data=pdf_data, headers=headers, options={"cloud_consent": True, "pages": pages})
            assert response.status_code == 202, response.text
            job = _wait(client, response.json()["id"])
            assert job["status"] == "done", job
            jobs.append(job["id"])
            path = container.pipeline.deps.artifacts.path(job["id"], "layout.json")
            assert not (path.parent / "parser" / "mineru.zip").exists()
            assert not (path.parent / "parser-tmp").exists()
            return job, LayoutResult.model_validate_json(path.read_bytes())

        first, result = run(partial)
        assert result.requested_pages is not None
        assert run(partial)[1] == result
        assert len(calls) == 1
        full, full_result = run()
        assert len(calls) == 2 and full_result.requested_pages is None
        focused, reused = run(other)
        assert reused == full_result and len(calls) == 2
        source = client.get(f"/api/jobs/{focused['id']}/document").json()
        assert source["title"] == "A Synthetic Title"
        assert len(source["pages"]) == 16
        assert source["segments"]
        assert all(
            any(block.startswith(f"p{i}-") for i in other) for s in source["segments"] for block in s["block_ids"]
        )
        for mode in ("mono", "dual"):
            response = client.get(f"/api/jobs/{first['id']}/export", params={"mode": mode})
            assert response.status_code == 200
            with pymupdf.open(stream=response.content, filetype="pdf") as exported:
                assert exported.page_count == 16

        run(other, {**HEADERS, "X-Parser-Key": "different-test-token"})
        assert len(calls) == 3
        configuration = "model=other|lang=en|formula=1|table=1"
        run(other)
        assert len(calls) == 4
        monkeypatch.setattr(runner, "LAYOUT_CACHE_VERSION", runner.LAYOUT_CACHE_VERSION + 1)
        run(other)
        assert len(calls) == 5

        backup = tmp_path / "metadata.db"
        export_metadata(tmp_path / "app.db", backup)
        for path in (tmp_path / "app.db", backup):
            with closing(sqlite3.connect(path)) as db:
                assert db.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'layout_cache%'").fetchall() == []
        with closing(sqlite3.connect(tmp_path / "layout_cache.db")) as db:
            assert db.execute("SELECT count(*) FROM layout_cache").fetchone() == (5,)
            assert client.delete(f"/api/jobs/{full['id']}").status_code == 204
            jobs.remove(full["id"])
            assert db.execute("SELECT count(*) FROM layout_cache").fetchone() == (5,)
            for job_id in jobs:
                assert client.delete(f"/api/jobs/{job_id}").status_code == 204
            assert db.execute("SELECT count(*) FROM layout_cache").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM layout_cache_refs").fetchone() == (0,)

    cache = container.pipeline.deps.layout_cache
    assert cache is not None
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        cache.get("absent", job_id="test")


def test_cancelled_layout_cache_write_joins_before_task_can_be_deleted(tmp_path, monkeypatch):
    import sqlite3
    import threading
    from contextlib import closing

    from pdftr.domain.job import Job
    from pdftr.pipeline.secrets import Secrets

    class Cacheable(FakeParser):
        cache_config_sig = "test"

    pipeline = build_container(
        Settings(data_dir=tmp_path, glossary_sources="", min_free_disk_mb=0),
        {"parser_factory": lambda *_: Cacheable(), "chat_factory": lambda *_: FakeChat()},
    ).pipeline
    cache = pipeline.deps.layout_cache
    assert cache is not None
    job = Job(id="0123456789abcdef", filename="example.pdf")
    pipeline.deps.store.save_job(job)
    pipeline.deps.artifacts.path(job.id, "original.pdf").write_bytes(make_pdf())

    async def run():
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        put = cache.put

        def blocking_put(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return put(*args, **kwargs)

        monkeypatch.setattr(cache, "put", blocking_put)
        pipeline.submit(job, Secrets(llm_base_url="", llm_api_key="", llm_model="", parser_token="test"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert pipeline.cancel(job.id)
            await asyncio.sleep(0)
            assert pipeline.is_running(job.id)
            with pytest.raises(usecases.UserError, match="任务进行中"):
                usecases.delete_job(pipeline, job.id)
        finally:
            release.set()
        assert await pipeline.wait_all(5)
        usecases.delete_job(pipeline, job.id)

    with closing(cache):
        asyncio.run(run())
        with closing(sqlite3.connect(tmp_path / "layout_cache.db")) as db:
            assert db.execute("SELECT count(*) FROM layout_cache").fetchone() == (0,)


def test_interleaved_exports_and_formula_revision_snapshot(client: TestClient):
    job = _wait(client, _upload(client).json()["id"])
    assert job["status"] == "done", job
    root = f"/api/jobs/{job['id']}"
    whole = client.get(f"{root}/document").json()
    flow = whole["flow"]
    assert flow["text_protocol"] == "flow-text-v1" and flow["content_version"] == job["content_version"]
    assert flow["translated_pages"] == [0, 1]
    assert len(flow["outline_targets"]) == len(whole["outline"])
    assert any(node["role"] == "title" and node["level"] == 0 for node in flow["front_matter"])
    chain = next(segment for segment in whole["segments"] if segment["formulas"])
    node = next(node for node in flow["nodes"] if node.get("segment_id") == chain["id"])
    assert node["source_render_key"] and node["target_render_key"]
    assert {link["side"] for link in node["links"]} == {"source", "target"}
    assert "raw_text" not in node
    old = flow["markdown_version"]
    assert re.fullmatch("[0-9a-f]{16}", old)

    def markdown(version: str, mode: str = "dual"):
        return client.get(f"{root}/flow/markdown", params={"v": version, "mode": mode})

    previous = markdown(old)
    assert previous.status_code == 200 and previous.headers["content-type"] == "text/markdown; charset=utf-8"
    assert previous.headers["cache-control"] == "private, no-store"
    assert previous.text.startswith("# 译:A Synthetic Title\n\n> A Synthetic Title")
    assert "$f(x)$" in previous.text and "#s-" not in previous.text

    edited = client.patch(
        f"/api/segments/{chain['id']}",
        json={"target": chain["target"], "formulas": {"m1": "f(x)+1"}},
    )
    assert edited.status_code == 200, edited.text
    (change,) = client.get(f"{root}/revisions").json()
    assert change["before"] == change["after"]
    assert change["before_formulas"] == {"m1": "f(x)"} and change["after_formulas"] == {"m1": "f(x)+1"}
    refreshed = client.get(f"{root}/document").json()["flow"]
    current = refreshed["markdown_version"]
    assert current != old
    now = next(item for item in refreshed["nodes"] if item["id"] == node["id"])
    assert now["target_render_key"] == node["target_render_key"] and now["links"] == node["links"]
    assert markdown(old).content == previous.content
    stale = markdown(old, "mono")
    assert stale.status_code == 409 and stale.headers["cache-control"] == "private, no-store"

    formats = {
        "pdf": "application/pdf",
        "reflow_pdf": "application/pdf",
        "markdown": "text/markdown",
        "markdown_zip": "application/zip",
        "html": "text/html; charset=utf-8",
    }
    for format, content_type in formats.items():
        params = {"format": format, "mode": "dual", "side": "left"}
        started = client.post(f"{root}/export/start", params=params)
        assert started.status_code in (200, 202) and started.json()["snapshot"] == current
        status = started.json()
        for _ in range(80):
            if status["status"] != "preparing":
                break
            time.sleep(0.05)
            polled = client.get(f"{root}/export/status", params={**params, "snapshot": current})
            assert polled.status_code == 200
            status = polled.json()
        assert status["status"] == "ready", status
        assert status["size_bytes"] > 0
        prepared = client.post(f"{root}/export/prepare", params=params)
        assert prepared.headers["cache-control"] == "no-store"
        assert prepared.json()["download_url"] == status["download_url"]
        result = client.get(status["download_url"])
        assert result.status_code == 200 and result.headers["content-type"].startswith(content_type)
        if format == "markdown":
            assert "/flow/markdown?" in status["download_url"]
            assert "$f(x)+1$" in result.text and result.content == markdown(current).content
            redirected = client.get(f"{root}/export", params={**params, "snapshot": current}, follow_redirects=False)
            assert redirected.status_code == 307 and redirected.headers["location"] == status["download_url"]
        elif format == "markdown_zip":
            with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
                (md,) = [name for name in archive.namelist() if name.endswith(".md")]
                assert b"$f(x)+1$" in archive.read(md)
                assert any(name.startswith("assets/") for name in archive.namelist())
                assert all(member.compress_type == 0 for member in archive.infolist())
        elif format == "html":
            assert status["filename"] == "A Synthetic Title_精读.html"
            assert status["size_bytes"] == len(result.content)
            assert result.headers["content-disposition"].startswith('attachment; filename="document.html";')
            assert result.headers["cache-control"] == "no-store"
            assert result.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
            assert result.headers["x-content-type-options"] == "nosniff"
            assert result.text.index("跨栏续接") < result.text.index("continues in the next column")
            assert 'class="inline-formula" src="data:image/png;base64,' in result.text
        else:
            with pymupdf.open(stream=result.content) as opened:
                assert opened[0].rect.width == pytest.approx(1200 if format == "pdf" else 595.28, abs=0.01)
        if format != "pdf":
            repeated = client.post(f"{root}/export/start", params={**params, "side": "right"})
            assert repeated.status_code == 200 and repeated.json()["download_url"] == status["download_url"]

    html_mono = client.get(f"{root}/export", params={"format": "html", "mode": "mono"})
    assert html_mono.status_code == 200 and "跨栏续接" in html_mono.text
    assert "continues in the next column" not in html_mono.text

    reverted = client.post(f"/api/segments/revisions/{change['id']}/revert")
    assert reverted.status_code == 200 and reverted.json()["formulas"]["m1"]["latex"] == "f(x)"
    changes = client.get(f"{root}/revisions").json()
    assert changes[0]["reverted_by"] == changes[1]["id"]
    assert changes[1]["before_formulas"] == {"m1": "f(x)+1"} and changes[1]["after_formulas"] == {"m1": "f(x)"}
    assert client.get(f"{root}/document").json()["flow"]["markdown_version"] == old
