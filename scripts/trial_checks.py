#!/usr/bin/env python3
"""Does this vault answer? trial.sh runs it in the sealed box, rescue.sh against the real services.

  trial_checks.py                    ask the services that run on this computer
  trial_checks.py --start            migrate, start REST, MCP and the web page, ask them, stop them
    --compare                          ... and hold the search test against the last nightly report
    --night MINUTES                    ... and run one short nightly pass
    --run COMMAND                      ... no checks: run COMMAND while the services are up

Run it in the repository, with the vault's Python environment: ports and token come from its
settings. Every check prints one line for the caller's table, with | between: the verdict (ok,
failed or skipped), what was checked, the value in the backup, the value here. The line
``first-answer`` holds the second in which a search found its note. No title, no question and no
value of a setting is ever printed. Exit code 1 when a check failed.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

if __name__ == "__main__":
    logging.disable(logging.CRITICAL)  # what kbcore logs in here names settings with their values
try:
    from kbcore import embed
    from kbcore.config import settings
except Exception as err:  # noqa: BLE001 — its text quotes the values of settings, so only names
    wrong = [str(e["loc"][0]) for e in err.errors()] if hasattr(err, "errors") else []
    sys.exit(f"trial_checks: the settings do not load ({type(err).__name__}): {', '.join(wrong)}")

SERVICES = {
    "kbrest": settings.kb_rest_port,
    "kbmcp": settings.kb_port,
    "kbweb": settings.kb_web_port,
}
START_SECONDS = 90
NOTES = 5  # how many notes are asked for: one title may be common
REPORT_PROJECT = "kb-system"
SEARCH_DROP = 0.05  # as large a fall as the nightly search test reports
SOCKETS = Path("/run/kb")  # box.sh: a socket "tcp-PORT" in it stands for that port outside
LOGS = Path("trial-logs")
HELLO = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "trial", "version": "1"},
    },
}
_failed: list[str] = []


def row(verdict: str, what: str, backup: object = "", here: object = "") -> None:
    if verdict == "failed":
        _failed.append(what)
    print(verdict, what, backup, here, sep="|", flush=True)


def note(text: str) -> None:
    print(f"  {text}", file=sys.stderr, flush=True)


def why(text: str) -> str:
    """What ended a program, from its output: the class of the error and the last line of ours.
    The message itself can quote a note or a setting."""
    after = re.findall(
        r'^  File ".*\n(?: +.*\n)*(?:[A-Za-z_]\w*\.)*([A-Za-z_]\w*)(?=:|$)', text, re.M
    )
    where = re.findall(r'^  File ".*?/((?:src|eval)/[^"]+)", line (\d+)', text, re.M)
    name = after[-1] if after else "an error"
    return f"{name} at {where[-1][0]}:{where[-1][1]}" if where else name


# --- asking the services --------------------------------------------------------------------------
class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object) -> None:
        return None  # an address that sends us on is an answer too


# No proxy of the caller's environment stands between this and a service on the same computer.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Stay)


def ask(service: str, path: str, *, token: bool = True, data: object = None, seconds: float = 120):
    """Status, headers and body of one request; status 0 when nobody answers."""
    request = urllib.request.Request(f"http://127.0.0.1:{SERVICES[service]}{path}")
    if token:
        request.add_header("Authorization", f"Bearer {settings.kb_token}")
    if data is not None:
        request.data = json.dumps(data).encode()
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json, text/event-stream")
    try:
        with _opener.open(request, timeout=seconds) as answer:
            return answer.status, answer.headers, answer.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers, err.read()
    except OSError:
        return 0, {}, b""


def rest(path: str, **params: object) -> list[dict]:
    """The list that one GET brings, empty when it brings an error."""
    query = "?" + urllib.parse.urlencode(params, doseq=True) if params else ""
    status, _, body = ask("kbrest", path + query)
    return json.loads(body) if status == 200 else []


def answers(service: str, proc: subprocess.Popen | None) -> bool:
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline and (proc is None or proc.poll() is None):
        if ask(service, "/", token=False, seconds=5)[0]:
            return True
        time.sleep(0.2)
    return False


# --- what a trial does first ----------------------------------------------------------------------
def migrate() -> bool:
    """Twice: the second run must find nothing left to do."""
    applied = []
    for _ in range(2):
        command = [sys.executable, "-m", "kbcore.migrate"]
        done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode:
            row("failed", "migrations", "", why(done.stderr))
            return False
        applied.append(len(re.findall(r"^applied ", done.stdout, re.M)))
    row("failed" if applied[1] else "ok", "migrations", "", f"{applied[0]} applied")
    return not applied[1]


@contextlib.contextmanager
def started() -> Iterator[dict[str, subprocess.Popen]]:
    """The three services, and the ports that trial.sh hands in as sockets."""
    LOGS.mkdir(exist_ok=True)
    helpers, running = [], {}
    try:
        for sock in sorted(SOCKETS.glob("tcp-*")):
            listen = f"TCP-LISTEN:{sock.name[4:]},bind=127.0.0.1,reuseaddr,fork"
            with (LOGS / f"{sock.name}.log").open("w") as log:
                helpers.append(subprocess.Popen(["socat", listen, f"UNIX:{sock}"], stderr=log))
        for name in SERVICES:
            with (LOGS / f"{name}.log").open("w") as log:
                command = [sys.executable, "-m", f"{name}.server"]
                running[name] = subprocess.Popen(command, stdout=log, stderr=log)
        yield running
    finally:
        for proc in (*helpers, *running.values()):
            proc.terminate()
        for proc in (*helpers, *running.values()):
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)


# --- the checks -----------------------------------------------------------------------------------
def silent_services(running: dict[str, subprocess.Popen]) -> list[str]:
    """Those that do not answer, each with a line that says why, as far as that can be told."""
    silent = [name for name in SERVICES if not answers(name, running.get(name))]
    for name in silent:
        log = LOGS / f"{name}.log"
        note(f"{name} does not answer" + (f": {why(log.read_text())}" if name in running else ""))
    return silent


def check_doors() -> None:
    """Nobody gets in without the token, and with it one does."""
    status, headers, _ = ask("kbweb", "/", token=False)
    page = status == 302 and headers["Location"].endswith("/login")
    without = [
        ask("kbrest", "/api/projects", token=False)[0],
        ask("kbmcp", "/mcp", token=False, data=HELLO)[0],
    ]
    shut = page and without == [401, 401]
    row("ok" if shut else "failed", "closed without the token", "", "yes" if shut else "NO")
    inside = [ask("kbrest", "/api/projects")[0], ask("kbmcp", "/mcp", data=HELLO)[0]]
    good = inside == [200, 200]
    row("ok" if good else "failed", "open with the token", "", "yes" if good else f"NO: {inside}")


def newest_notes() -> list[dict]:
    """The newest confirmed notes in the projects that were used last."""
    projects = [project["name"] for project in rest("/api/projects")[:10]]
    for trust in ({"trust": "verified"}, {}):  # a young vault may have none that is confirmed
        notes = [
            item
            for name in projects
            for item in rest("/api/timeline", project=name, limit=20, **trust)
            if item["status"] == "active" and item["type"] not in ("report", "summary")
        ]
        if notes:
            return sorted(notes, key=lambda item: item["created_at"], reverse=True)[:NOTES]
    return []


def check_notes() -> bool:
    """A note is found by its title and has neighbours. True when meaning took part in it."""
    notes = newest_notes()
    if not notes:
        row("failed", "notes found by title", "", "there is no note")
        return False
    found = near = 0
    by_words = False
    with contextlib.suppress(Exception):  # a cold model takes longer to load than a search waits
        embed.embed_query("warm up", patient=True)
    for item in notes:
        query = urllib.parse.urlencode({"q": item["title"], "k": 10})
        status, headers, body = ask("kbrest", f"/api/search?{query}")
        by_words |= "X-KB-Search-Note" in headers
        if status == 200 and item["item_id"] in [hit["item_id"] for hit in json.loads(body)]:
            found += 1
            if found == 1:
                print("first-answer", int(time.time()), sep="|", flush=True)
        near += bool(rest(f"/api/similar/{item['item_id']}"))
    # More than half is enough: a title can be so common that ten other notes come first.
    count = len(notes)
    row("ok" if found * 2 > count else "failed", "notes found by title", "", f"{found} of {count}")
    alone = "skipped" if count == 1 else "failed"
    row("ok" if near * 2 > count else alone, "notes with neighbours", "", f"{near} of {count}")
    row("skipped" if by_words else "ok", "search by meaning", "", "off" if by_words else "on")
    return not by_words


def search_test() -> None:
    """The private questions, held against the newest nightly report inside the copy: against
    what the live vault measured on these notes."""
    note("running the search test")
    command = [sys.executable, "eval/run_eval.py", "--compare"]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        reason = why(done.stderr) if done.stderr.strip() else "a slip in the question file"
        row("failed", "search test", "", reason)
        return
    pairs = re.findall(r"^(hit@5|MRR): ([\d.]+) -> ([\d.]+)$", done.stdout, re.M)
    changed = re.findall(r"^  (#\d+: .*)$", done.stdout, re.M)
    if not pairs:
        alone = re.search(r"^(hit@5: [\d.]+) +(MRR: [\d.]+)$", done.stdout, re.M)
        what = f"{alone[1]}, {alone[2]}, nothing to compare with" if alone else "no questions"
        row("skipped", "search test", "", what)
        changed = [f"#{n}: FAIL" for n in re.findall(r"^ *(\d+) +\S+ +FAIL\b", done.stdout, re.M)]
    for name, then, now in pairs:
        fell = round(float(then) - float(now), 4) > SEARCH_DROP
        row("failed" if fell else "ok", f"search test, {name}", then, now)
    for line in changed:
        note(f"question {line}")
    tally = re.search(r"^rerank: active (\d+) / fallback (\d+) / off (\d+)$", done.stdout, re.M)
    if tally and (without := int(tally[2]) + int(tally[3])):
        note(f"{without} of {without + int(tally[1])} questions had no reranker, which costs hits")


def short_night(minutes: int) -> None:
    """One nightly pass of about ``minutes``: half of it for reading what waits, the other half
    for a few pieces of each further step."""
    note(f"one nightly pass of about {minutes} minutes")
    now = datetime.now()
    end = min(now + timedelta(minutes=minutes), now.replace(hour=23, minute=59))
    limits = {
        "KB_DRAIN_DEADLINE": f"{end:%H:%M}",
        "KB_DRAIN_DEADLINE_DAYS": "",
        "KB_TAIL_RESERVE_MINUTES": str(minutes // 2),
        "KB_DRAIN_COHORT": "2",
        "KB_REVIEW_TRIAGE_BATCH": "10",
        "KB_CONTRADICTION_PAIR_CAP": "10",
        "KB_XTWIN_CAP": "10",
        "KB_SUMMARY_MINUTES": str(max(1, minutes // 5)),
        "KB_EVAL_IN_CONSOLIDATION": "false",
    }
    began = datetime.now(UTC)
    command = [sys.executable, "-m", "kbworker.consolidate"]
    most = 2 * minutes + 10
    try:
        with (LOGS / "night.log").open("w") as log:
            done = subprocess.run(
                command, env=os.environ | limits, stdout=log, stderr=log, timeout=most * 60
            )
    except subprocess.TimeoutExpired:
        row("failed", "short night", "", f"not done after {most} minutes")
        return
    reports = [
        item["meta"]
        for item in rest("/api/timeline", project=REPORT_PROJECT, types="report", limit=5)
        if item["meta"].get("consolidation") and datetime.fromisoformat(item["created_at"]) > began
    ]
    if done.returncode or not reports:
        row("failed", "short night", "", why((LOGS / "night.log").read_text()))
        return
    broken = reports[-1].get("steps_failed") or []
    for name in broken:
        note(f"this step failed: {name}")
    steps = len(reports[-1].get("step_secs") or [])
    good = f"{steps - len(broken)} of {steps} steps"
    row("failed" if broken else "ok", "short night", "", good)


def run(command: str) -> int:
    """``command`` with the caller's terminal. The box has cut it off from that terminal, so a
    shell gets one of its own (script), or Ctrl-C would end the whole trial."""
    shell = ["bash", "-c", command]
    if sys.stdin.isatty():
        shell = ["script", "-q", "-e", "-c", command, "/dev/null"]
    return subprocess.run(shell).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description="Does this vault answer?")
    parser.add_argument("--start", action="store_true")
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--night", type=int, default=0)
    parser.add_argument("--run", default="")
    args = parser.parse_args()
    if args.start and not args.run and not migrate():
        return 1
    with started() if args.start else contextlib.nullcontext({}) as running:
        silent = silent_services(running)
        if args.run:  # also when one is silent: this is the way to find out why
            return run(args.run)
        row("failed" if silent else "ok", "services answer", "", f"{3 - len(silent)} of 3")
        if silent:
            return 1
        check_doors()
        meaning = check_notes()
        if args.compare and meaning:
            search_test()
        elif args.compare:
            row("skipped", "search test", "", "needs the search by meaning")
        if args.night:
            short_night(args.night)
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
