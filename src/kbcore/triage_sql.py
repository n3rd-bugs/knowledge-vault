"""kbcore.triage_sql — the ONE spelling of the triage JSON-path SQL (KB 21332).

Review #4's fresh-maintainer catch (Sonnet): the SQL predicates over
``review_queue.detail``'s triage object were copy-pasted across five modules
(store, apply, expire, auto-apply, count), and a drifted copy would silently
split "has a triage verdict" between the surfaces that write and read it. They
now live HERE and only here; :mod:`kbcore.review_triage` re-exports them as the
established public face (the digest/tail_steps seam pattern — this file exists
only because the 300-line ratchet left no room in review_triage itself).

CONSTANT SQL TEXT ONLY: callers pass a constant column expression
(``'rq.detail'`` / ``'detail'``) and interpolate the returned fragment into
constant SQL — every VALUE still travels as a bound parameter (CLAUDE.md:
parameterized SQL only). Byte-identity with the historic literals is pinned in
tests/test_wave_e_hygiene.py, which also fails any module that spells the
literal again.
"""

from __future__ import annotations

TRIAGE_KEY = "triage"
TRIAGE_KEY_SQL = f"'{TRIAGE_KEY}'"
#: Where auto-apply's dead-target re-queue parks the displaced verdict
#: (kbcore.review_apply_rows.invalidate_dead_dup).
TRIAGE_PRIOR_KEY = "triage_prior"
TRIAGE_PRIOR_KEY_SQL = f"'{TRIAGE_PRIOR_KEY}'"


def sql_has_triage(detail: str = "rq.detail") -> str:
    """Null-safe "row carries a stored triage" existence predicate on ``detail``."""
    return f"COALESCE({detail}, '{{}}'::jsonb) ? {TRIAGE_KEY_SQL}"


def sql_not_triaged(detail: str = "rq.detail") -> str:
    """Negation of :func:`sql_has_triage`, spelled once (selection + count sites)."""
    return f"NOT ({sql_has_triage(detail)})"


def sql_triage_obj(detail: str = "rq.detail") -> str:
    """The stored triage OBJECT (jsonb ``->``), e.g. for moving it aside whole."""
    return f"{detail}->{TRIAGE_KEY_SQL}"


def sql_triage_field(field: str, detail: str = "rq.detail") -> str:
    """One triage scalar as text (jsonb ``->>``); ``field`` is a CONSTANT name."""
    return f"{sql_triage_obj(detail)}->>'{field}'"


def sql_triage_prior_field(field: str, detail: str = "rq.detail") -> str:
    """One displaced-verdict scalar as text; ``field`` is a CONSTANT name."""
    return f"{detail}->{TRIAGE_PRIOR_KEY_SQL}->>'{field}'"


#: Where :mod:`kbcore.triage_rest` stamps a row whose triage attempt stored nothing, and
#: where a stored verdict moves that stamp aside (audit kept, Invariant 5).
TRIAGE_FAILED_KEY = "triage_failed"
TRIAGE_FAILED_KEY_SQL = f"'{TRIAGE_FAILED_KEY}'"
TRIAGE_FAILED_PRIOR_KEY_SQL = "'triage_failed_prior'"


def _failed(detail: str) -> str:
    return f"{detail}->{TRIAGE_FAILED_KEY_SQL}"


def sql_triage_ours(detail: str = "rq.detail") -> str:
    """NULL-safe "the row's failure stamp was written under the CURRENT generation scope"
    (named parameter ``%(rest_scope)s``; :func:`kbcore.triage_rest.scope`)."""
    return f"COALESCE({_failed(detail)}->>'scope' = %(rest_scope)s, false)"


def sql_triage_resting(detail: str = "rq.detail") -> str:
    """NULL-safe "the row's last triage attempt stored nothing and it still rests" (KB 68379):
    a current-scope stamp whose numeric ``at_epoch`` lies in (``%(rest_since)s``,
    ``%(rest_ceil)s``]. Only a numeric ``at_epoch`` is ever cast, inside a CASE, so a
    malformed stamp cannot raise — it just does not rest the row, and neither does a stamp
    dated past the ceiling (a fast clock must not park a row)."""
    at = f"({_failed(detail)}->>'at_epoch')::numeric"
    return (
        f"COALESCE(CASE WHEN jsonb_typeof({_failed(detail)}->'at_epoch') = 'number' "
        f"THEN {sql_triage_ours(detail)} AND {at} > %(rest_since)s AND {at} <= %(rest_ceil)s "
        "END, false)"
    )


def sql_triage_attempts(detail: str = "rq.detail") -> str:
    """Failed attempts recorded under the current scope (``%(rest_scope)s``): 0 when the
    stamp is absent, foreign or malformed. Never raises."""
    return (
        f"COALESCE(CASE WHEN jsonb_typeof({_failed(detail)}->'count') = 'number' "
        f"AND {sql_triage_ours(detail)} THEN floor(({_failed(detail)}->>'count')::numeric) "
        "END, 0)"
    )


def sql_triage_stamped(detail: str = "rq.detail") -> str:
    """Null-safe "the row carries a failure stamp": the ORDER BY key that puts every row
    due for a retry after the fresh ones."""
    return f"COALESCE({detail}, '{{}}'::jsonb) ? {TRIAGE_FAILED_KEY_SQL}"


#: ``meta.extraction_pipeline.verified_by`` of an item that only the primary model found and
#: for which the second judge saw no support in the transcript (kbworker.judging).
JUDGE_DOUBTED = "secondary-judge-failed"


def sql_judge_doubted(meta: str = "i.meta") -> str:
    """Null-safe "the second judge found no support for the row's item"."""
    return f"COALESCE({meta}->'extraction_pipeline'->>'verified_by' = '{JUDGE_DOUBTED}', false)"


def sql_retire_failure_stamp(detail: str = "detail") -> str:
    """``detail`` with its failure stamp moved aside to ``triage_failed_prior`` — the
    expression a stored verdict writes from (a later re-queue must not read as resting).
    A row without a stamp gains no key."""
    base = f"COALESCE({detail}, '{{}}'::jsonb)"
    return (
        f"({base} - {TRIAGE_FAILED_KEY_SQL}) || CASE WHEN {base} ? {TRIAGE_FAILED_KEY_SQL} "
        f"THEN jsonb_build_object({TRIAGE_FAILED_PRIOR_KEY_SQL}, {_failed(detail)}) "
        "ELSE '{}'::jsonb END"
    )


def sql_closed_by_hand(detail: str = "rq.detail") -> str:
    """For a RESOLVED row: "no automation closed it".

    An ``auto_resolution`` stamp names what closed the row, with two exceptions: one that was
    reopened, and one that only marks an open row (a verdict sent back for a new one, or one
    that nothing can resolve). A person who then rejects the row leaves such a stamp as it is.
    The moot sweep keeps ``undone_at`` in its own stamp; there it is the sweep that closed it."""
    kind = f"{detail}->'auto_resolution'->>'kind'"
    return (
        f"({kind} IS NULL OR {kind} IN ('triage_invalidated', 'triage_unresolvable') "
        f"OR {detail}->'auto_resolution'->>'shown_again' IS NOT NULL "
        f"OR ({kind} <> 'item_retired' AND {detail}->'auto_resolution'->>'undone_at' IS NOT NULL))"
    )


def sql_brought_back(item: str = "i") -> str:
    """Whether the owner took back that the item had gone: `kb review restore`, `kb archive --undo`
    or `kb review undo-auto`. The last one left its mark only on the row that asks about the note
    before 29 December 2026. The undo of a quiet expiry leaves the same mark on another kind of
    row, and there no note had gone."""
    return (
        f"(COALESCE({item}.meta, '{{}}'::jsonb) ?| ARRAY['restored', 'unarchived'] OR EXISTS ("
        f"SELECT 1 FROM review_queue own WHERE own.item_id = {item}.id "
        "AND own.reason = 'unverified_extraction' AND own.detail->'auto_resolution' ? 'undone_at' "
        "AND own.detail->'auto_resolution'->>'kind' = 'auto_applied_reject'))"
    )


def sql_verdict_applied(detail: str = "rq.detail", status: str = "i.status") -> str:
    """Null-safe "the item is in the state that this row's auto-apply stamp leaves behind"
    (``review_apply_rails.APPLIED_STATUS``), and nobody has undone it."""
    stamp = f"{detail}->'auto_resolution'"
    return (
        f"COALESCE({stamp}->>'kind' = 'auto_applied_reject' AND {stamp}->>'undone_at' IS NULL "
        f"AND {status} = CASE {stamp}->>'action' WHEN 'reject_noise' THEN 'archived' "
        "WHEN 'reject_duplicate' THEN 'duplicate' END, false)"
    )


def sql_worth_a_yes(detail: str = "rq.detail") -> str:
    """Null-safe "a strong model would confirm the note": such a row waits for the owner
    (:mod:`kbcore.review_verdicts` sets the mark)."""
    return f"COALESCE({detail} ? 'confirm', false)"


def sql_batch_reserved(*, unanswered: bool = False) -> str:
    """Other batches wait a day. The night waits only while the reader owes a verdict."""
    pending = "AND NOT (b.value ? 'verdict' OR b.value ? 'done')" if unanswered else ""
    return f"""EXISTS (SELECT 1 FROM jsonb_each(rq.detail->'batches') b
                       WHERE (b.value->>'at')::timestamptz > now() - interval '24 hours'
                       {pending})"""
