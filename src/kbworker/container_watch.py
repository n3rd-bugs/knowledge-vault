"""kbworker.container_watch — one push when a container of this server keeps crashing.

Docker starts a container that crashed again, for ever and without a word: the service is gone
most of the time, and the first to notice is whoever needs it. kb-worker runs outside of Docker,
so its loop asks every five minutes how often each container was started again. A single crash is
only logged. :data:`CRASHES` of them within :data:`WINDOW` send one push, and the next one comes
only when that long has passed without a crash.

Nothing is said about a container that is stopped: that is how the owner closes the public
address. And Docker counts from 0 again when a container is made anew, so a deploy is no crash.
"""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass, field

from kbcore import notify
from kbcore.migrate import MIGRATIONS_DIR

logger = logging.getLogger("kbworker.watcher")

CHECK_INTERVAL = 300.0  # seconds between two looks
WINDOW = 3600.0
CRASHES = 3
_COMPOSE_FILE = MIGRATIONS_DIR.parent / "docker-compose.yml"


@dataclass
class _Seen:
    count: int  # how often Docker says it started the container again
    crashes: list[float] = field(default_factory=list)  # when we noticed one, within WINDOW
    told: bool = False


_seen: dict[str, _Seen] = {}


def _docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30, check=True)
    return done.stdout


def restarts() -> dict[str, int]:
    """How often each container of this installation was started again by Docker."""
    name = re.search(r"^name:\s*(\S+)", _COMPOSE_FILE.read_text(encoding="utf-8"), re.M)
    label = f"label=com.docker.compose.project={name[1] if name else ''}"
    ids = _docker("ps", "--all", "--quiet", "--filter", label).split()
    if not ids:
        return {}
    lines = _docker("inspect", "--format", "{{.Name}} {{.RestartCount}}", *ids).splitlines()
    counts = dict(line.split() for line in lines)
    return {container.lstrip("/"): int(count) for container, count in counts.items()}


def check(now: float) -> list[str]:
    """Look once, at ``now`` (seconds of any steady clock); the containers a push named.

    Never raises: a server without Docker has nothing to watch, and a Docker that does not
    answer has stopped the push server too.
    """
    try:
        counts = restarts()
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        logger.debug("the containers could not be asked: %s", type(e).__name__)
        return []
    looping = []
    for container, count in counts.items():
        seen = _seen.setdefault(container, _Seen(count))
        new = count - seen.count
        seen.count = count
        if new > 0:
            seen.crashes += [now] * new
            logger.warning("%s crashed: Docker started it again (%d times)", container, new)
        seen.crashes = [at for at in seen.crashes if now - at < WINDOW]
        if not seen.crashes:
            seen.told = False
        elif len(seen.crashes) >= CRASHES and not seen.told:
            looping.append(container)
    if not looping:
        return []
    lines = [
        f"ALERT: {container} keeps crashing: {len(_seen[container].crashes)} times in an hour"
        for container in looping
    ]
    lines.append(f"Why: docker logs --tail 50 {looping[0]}")
    if not notify.push_digest(lines, title="KB ALERT", priority="high"):
        return []  # asked again at the next look
    for container in looping:
        _seen[container].told = True
    return looping
