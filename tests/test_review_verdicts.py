"""What a strong model said about a batch of machine notes (kbcore.review_verdicts), carried out
and taken back. Real DB in kb_test; no model is called anywhere here, an answer is a text."""

from __future__ import annotations

import pytest

from kbcore import review_apply, review_apply_rails, review_apply_rows, review_triage
from kbcore.config import settings
from tests.review_batch_notes import note, row, status, verdict

pytestmark = pytest.mark.usefixtures("kb")


# --- the row of a kept note ----------------------------------------------------


def test_a_kept_row_closes_and_the_undo_of_its_batch_opens_it_again():
    item, qid = note("kept")
    _other, q_other = note("other")
    verdict(qid, "reject_noise")  # the local model thought otherwise
    assert review_apply_rows.close_kept(qid, "7f3a12", "batch: sonnet")
    assert review_apply_rows.close_kept(q_other, "aaaaaa", "batch: sonnet")
    assert not review_apply_rows.close_kept(qid, "7f3a12", "batch: sonnet"), "closed already"

    resolved, detail = row(qid)
    stamp = detail["auto_resolution"]
    assert resolved and (stamp["kind"], stamp["batch"]) == ("batch_kept", "7f3a12")
    assert stamp["by"] == "batch: sonnet" and stamp["at"]
    assert status(item) == ("active", "unverified"), "a kept note is not a confirmed one"

    assert review_apply.undo_auto_applied(batch="7f3a12", dry_run=True) == [qid]
    assert review_apply.undo_auto_applied(batch="7f3a12") == [qid]
    assert row(qid)[0] is False and row(q_other)[0] is True
    assert status(item) == ("active", "unverified")
    assert review_apply.undo_auto_applied(batch="7f3a12") == []
    assert qid not in {r.qid for r in review_apply_rails.candidates()}, "the night leaves it alone"


def test_a_stored_verdict_names_the_model_that_gave_it():
    _item, qid = note("judged")
    assert review_triage.store_triage(qid, {"action": "keep"}, model="sonnet")
    assert row(qid)[1]["triage"]["model"] == "sonnet"
    assert review_triage.store_triage(qid, {"action": "keep"})
    assert row(qid)[1]["triage"]["model"] == settings.kb_extract_model
