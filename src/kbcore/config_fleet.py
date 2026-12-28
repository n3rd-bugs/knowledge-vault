"""kbcore.config_fleet — resend-guard, fleet-flush telemetry and resend-repair knobs.

Mixin split (2026-09-11, flush proposal v2 / KB 33784, root cause KB 33783):
config.py sits at its size-ratchet ceiling (433), so the wave-S knobs live here,
mixed into :class:`kbcore.config.Settings` exactly as ``LLMSettings`` and
``SettingsViews`` are (see config_llm's docstring for the verified
pydantic-settings inheritance semantics). Never instantiate this class on its
own: config flows through ``kbcore.config.settings`` only (CLAUDE.md hard rule).
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class FleetSettings(BaseSettings):
    """Wave-S knobs, mixed into ``kbcore.config.Settings``."""

    # Server-side resend guard: a transcript chunk (kind='session', uri 'session:<sid>')
    # whose (uri, content_hash) already exists under ANOTHER project is refused as a
    # duplicate — the resend of a resumed session under a drifted project name can no
    # longer become rows. Kill switch: false restores the pre-020 behaviour, no deploy.
    kb_ingest_resend_guard: bool = True
    # Same-principal probe: the same chunk hash arriving under a DIFFERENT session uri
    # from the same submitter (a /branch or --fork-session copy of the transcript) is
    # refused too. Same-principal only — project-agnostic would refuse fixture reuse.
    kb_ingest_xsession_guard: bool = True
    # So many pieces of conversations may wait to be read; then the KB refuses new ones (429) and
    # they stay on the machines that sent them. The limit protects the disk: a piece is a third of
    # a megabyte on average, one at most. 0 = no limit.
    kb_ingest_max_pending: int = Field(default=20_000, ge=0)
    # Projects whose amounts of money in rupees are not stored, comma separated, or "*" for all
    # (kbcore.scrub_amounts). Empty = none.
    kb_amounts_out: str = ""
    # A box with rows in the last 30 days but none in this many hours is named in the
    # digest as FLEET SILENT (evidence-of-work, no heartbeat endpoint).
    kb_fleet_silent_hours: int = 72
    # kb-worker sends one push when the newest nightly report is older than this many hours
    # (kbworker.silence_watch): a pass that hangs or never starts sends none itself. Over a
    # weekend, when one pass may read for two days, it waits a day longer. 0 = never.
    kb_silence_alert_hours: int = 48
    # The morning push gets an ALERT line when the disk of KB_RAW, or of KB_BACKUPS where that
    # is another filesystem, is this full, in percent (kbworker.digest_health_lines). 0 = never.
    kb_disk_alert_pct: int = 80
    # The backup reads how much room the offsite account has left, and the weekly push shows it.
    # When it lasts fewer weeks than this, the morning push gets an ALERT line
    # (kbworker.digest_drive_lines). 0 = it is not read, and there is no line.
    kb_drive_alert_weeks: int = 0
    # Once a week the morning push says that the offsite copy was not opened with the owner's key
    # (scripts/offsite_proof.sh) for more than so many days. 0 = never.
    kb_offsite_proof_days: int = 0
    # A stamped session whose latest chunk ends below its transcript size for longer
    # than this is an OPEN TAIL (the flush stopped short and nothing resumed it).
    kb_fleet_tail_hours: int = 24
    # When true, rows without flush stamps count as a stale-hook signal. Stays false
    # until every box runs a stamping hook (rollout, proposal §5 step 5).
    kb_fleet_require_stamps: bool = False
    # Signed releases of the session hooks (kbcore.hook_release): where they are kept, and the
    # key that `make deploy` signs them with. No container may see the key. It is made on the
    # first release; every machine knows its public half, so it belongs into the settings backup.
    kb_hook_releases: Path = Path("~/kb/hook-releases")
    kb_hook_signing_key: Path = Path(__file__).resolve().parents[2] / "hook-release.key"
    # Digest alert threshold: refused resend rows per night above which the digest shouts
    # (a box on the old hook resending from byte 0 costs wire, never rows — but say so).
    kb_resend_alert_per_night: int = 50
    # RESEND ALERT (wave C.2, KB 49064): one session whose stamped rows in the digest
    # window re-sent at least this many MB of bytes the same principal had ALREADY
    # covered (sum of meta.overlap.bytes), or at least this many such rows — either
    # trips. A value <= 0 DISABLES that criterion alone; both <= 0 disables the alert
    # (kbcore.fleet_overlap skips its query; the quiet 'overlap rows N' fact stays).
    # Telemetry only (proposal_v2 amendment 3): nothing refuses on it.
    kb_resend_alert_mb: float = 10.0
    kb_resend_alert_rows: int = 20
    # Median MB the nightly extracts per night (measured 2026-09: 6-86, median ~28); the
    # repair prints "GPU-nights reclaimed" with it. Reporting only.
    kb_repair_mb_per_gpu_night: int = 28
    # Session mail (kbcore.mail, owner decision 2026-12-18). Messages one ADDRESS may send
    # in an hour: it stops two sessions waking each other endlessly. 0 switches sending off.
    kb_mail_hourly_limit: int = 20
    # Urgent messages are counted on their own, so ordinary mail can never block one.
    kb_mail_urgent_hourly_limit: int = 60
    # Posts in channels, ordinary and urgent counted apart: each one wakes every member.
    kb_mail_channel_hourly_limit: int = 10
    # A claude.ai chat may act for a mailbox after the owner signed in with Google
    # (kbcore.mail_takeover, owner decision 2026-12-19). False removes the tools.
    kb_mail_over_mcp: bool = True
    # How long after its last use from such a chat new mail is announced on the phone. 0 = never.
    kb_mail_push_hours: int = 24
    # One mailbox (project/machine) that can exchange mail with the sessions of EVERY project,
    # without a pool (owner decision 2026-12-20). Meant for one without a session, which the
    # owner uses from claude.ai: new mail for it is always announced. Empty = there is none.
    kb_mail_hub: str = ""

    # The owner's list of all sessions (kbcore.session_state): for how many days a session stands
    # on it with its last words; older ones are folded. 0 or empty = off: nothing is noted.
    kb_status_days: int = 0
    # Machines at which only the owner answers the question dialogs of Claude Code, as they stand
    # behind the @ of a token's name; "owner" is the master token. What is answered there becomes
    # a note with the mark of the owner's own words (kbworker.answers). Empty = no such notes.
    kb_answer_machines: str = ""
    # Projects whose sessions are asked, right after a compaction, to save what will last
    # (kbcore.save_request). Empty = nobody is asked.
    kb_save_request_projects: str = ""

    # Projects of one client that read each other: "acme=acme-api,acme-web;globex=...".
    # Tells kbcore which read grants to write (kb project group sync, and new tokens);
    # the grants are the authority. The nightly drain also asks it whose items may be filed
    # under kb-system (kbcore.project_router). Empty = no groups (kbcore.project_groups).
    kb_project_groups: str = ""
    # Ask the search test's questions once more as a session hook of such a group would
    # (kbworker.eval_group): one more search per question and night, figures in the report only.
    kb_eval_group_variant: bool = False

    @field_validator("kb_status_days", mode="before")
    @classmethod
    def _empty_is_off(cls, value: object) -> object:
        return 0 if isinstance(value, str) and not value.strip() else value
