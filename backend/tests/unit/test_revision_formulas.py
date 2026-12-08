"""使用真实 SQLite 验证公式快照、历史兼容和事务回滚。"""

import hashlib

import pytest

from pdftr.domain.ir import Revision, Segment, SegmentStatus
from pdftr.domain.job import Job, JobStatus
from pdftr.pipeline.flow import snapshot
from pdftr.storage.sqlite import SqliteStore

JOB_ID = "0123456789abcdef"


@pytest.fixture()
def saved(tmp_path):
    store = SqliteStore(tmp_path / "app.db")
    job = Job(id=JOB_ID, filename="synthetic.pdf", status=JobStatus.DONE, stage="done", content_version=2)
    seg = Segment(
        id="one", job_id=JOB_ID, block_ids=["b0"], source="Variables <m1/> and <m2/>",
        target="变量 <m1/> 和 <m2/>", status=SegmentStatus.EDITED, formulas={"m2": "y", "m1": "x"},
    )  # fmt: skip
    store.create_job(job)
    store.replace_segments(JOB_ID, [seg])
    try:
        yield store, job, seg
    finally:
        store.close()


def test_formula_only_edit_updates_snapshot_and_revert_restores_it(saved):
    store, job, before = saved
    after = before.model_copy(update={"formulas": {"m1": "x^2", "m2": "y"}})
    store.commit_edit(before, after)
    [change] = store.revisions(JOB_ID)
    assert change.before == change.after
    assert change.before_formulas == before.formulas and change.after_formulas == after.formulas
    snap_job, segs = store.job_segments(JOB_ID)
    assert snap_job == job and segs == [after]
    assert snapshot(job, segs) != snapshot(job, [before])
    assert store.commit_revert(change.id) == before
    change, undo = store.revisions(JOB_ID)
    assert undo.reverts == change.id and change.reverted_by == undo.id
    assert undo.before_formulas == after.formulas and undo.after_formulas == before.formulas
    assert snapshot(job, store.segments(JOB_ID)) == snapshot(job, [before])


@pytest.mark.parametrize("history", [None, {}])
def test_old_revision_null_keeps_current_formula_but_known_empty_restores_empty(saved, history):
    store, _, before = saved
    rev = store.add_revision(Revision(
        job_id=JOB_ID, segment_id=before.id, action="edit",
        before="Old translation", after=before.target,
        before_status=SegmentStatus.DONE, after_status=SegmentStatus.EDITED,
        before_formulas=history,
    ))  # fmt: skip
    restored = store.commit_revert(rev.id)
    expected = before.formulas if history is None else history
    assert restored.formulas == expected
    assert store.revisions(JOB_ID)[-1].after_formulas == expected


@pytest.mark.parametrize("action", ["edit", "revert", "retranslate"])
def test_failed_revision_write_rolls_back_every_change(saved, monkeypatch, action):
    store, job, before = saved
    after = before.model_copy(update={"target": "Changed", "formulas": {"m1": "a"}})
    change = store.add_revision(Revision(
        job_id=JOB_ID, segment_id=before.id, action="edit", before="Earlier",
        after=before.target, before_status=SegmentStatus.DONE, after_status=SegmentStatus.EDITED,
        before_formulas={"m1": "original"},
    ))  # fmt: skip
    insert = store._insert_revision

    def fail_after_insert(rev):
        insert(rev)
        raise RuntimeError("synthetic transaction failure")

    monkeypatch.setattr(store, "_insert_revision", fail_after_insert)
    with pytest.raises(RuntimeError, match="synthetic transaction failure"):
        if action == "edit":
            store.commit_edit(before, after)
        elif action == "revert":
            store.commit_revert(change.id)
        else:
            store.commit_retranslate(
                expected_job=job, expected_before={before.id: before}, updated_segments=[after],
                revisions_to_add=[change], cost_delta_cny=0.5, used_fallback=True,
            )  # fmt: skip
    assert store.job_segments(JOB_ID) == (job, [before])
    assert store.revisions(JOB_ID) == [change]


def test_digest_serialization_is_order_independent_and_includes_source(saved):
    _, job, before = saved
    other = before.model_copy(update={"id": "aaa", "source": "Another", "target": None, "formulas": {}})
    data = (
        f'[37,15,"flow-text-v1","{JOB_ID}",2,[["aaa","Another",null,"edited",[]],'
        '["one","Variables <m1/> and <m2/>","变量 <m1/> 和 <m2/>","edited",[["m1","x"],["m2","y"]]]]]'
    )
    expected = hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]
    assert snapshot(job, [before, other]) == expected
    sorted_formulas = before.model_copy(update={"formulas": dict(sorted(before.formulas.items()))})
    assert snapshot(job, [other, sorted_formulas]) == expected
    assert snapshot(job, [before, other.model_copy(update={"source": "Different"})]) != expected
