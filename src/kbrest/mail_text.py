"""kbrest.mail_text — how a session message is shown as plain text.

Every body line is shown behind ``| ``, so a message can never imitate the header of
another message or a line of the program around it. What the KB verified about a sender
(project/machine) is always shown apart from what the sender says it is (the label).
"""

from __future__ import annotations

from datetime import UTC, datetime

from kbcore import mail, mail_identity

# Of a command's output above 30,000 characters, Claude Code shows the first 2 KB only.
DISPLAY_BYTES = 20_000
MAX_LINES = 30  # one-line entries in one answer


def stamp(at: datetime | None) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if at else "not yet"


def size(text: str) -> int:
    return len(text.encode("utf-8"))


def fit(lines: list[str], room: int) -> list[str]:
    """The first lines that fit into ``room`` bytes, at most MAX_LINES of them."""
    out = []
    for line in lines[:MAX_LINES]:
        room -= size(line) + 1
        if room < 0:
            break
        out.append(line)
    return out


def quoted(body: str) -> str:
    # Control characters could move the cursor, and rarer line separators start a new line
    # in some terminals: neither may escape the "| ".
    text = body.replace("\r\n", "\n")
    clean = "".join(c if c in "\n\t\u00a0" or c.isprintable() else "\ufffd" for c in text)
    return "\n".join(f"| {line}" for line in clean.split("\n"))


def one_line(subject: str) -> str:
    return quoted(subject)[2:]


def sender(msg: mail.Message) -> str:
    who = mail_identity.parse_address(msg.from_address)
    claim = f' (says it is "{who.label}")' if who.label else ""
    return f"{who.verified}{claim}"


def brief(msg: mail.Message) -> str:
    """One line, for a tool that reports every line it sees as an event."""
    who = mail_identity.parse_address(msg.from_address)
    return (
        f"mail #{msg.id} no.{msg.seq} verified={who.verified} claimed={who.label or '-'} "
        f"urgent={'yes' if msg.urgent else 'no'} subject={one_line(msg.subject)}"
    )


def older(msg: mail.Message) -> str:
    """One line for a message that was shown before and is not done yet."""
    mark = " · URGENT" if msg.urgent else ""
    return (
        f"#{msg.id} (no. {msg.seq}) from {sender(msg)} · {stamp(msg.created_at)}{mark}: "
        f"{one_line(msg.subject)}"
    )


def _head(msg: mail.Message) -> str:
    head = f"#{msg.id} (no. {msg.seq}) from {sender(msg)} · {stamp(msg.created_at)}"
    head += "" if msg.read_at else " · NEW"
    head += " · URGENT" if msg.urgent else ""
    head += f" · reply to #{msg.reply_to}" if msg.reply_to else ""
    return f"{head}\nSubject: {one_line(msg.subject)}"


def render(msg: mail.Message) -> str:
    """The whole message, or as much as one answer may hold with a note that says so."""
    body = quoted(msg.body)
    if size(body) > DISPLAY_BYTES:
        body = body.encode("utf-8")[:DISPLAY_BYTES].decode("utf-8", "ignore")
        body += f"\n[CUT HERE: too long to show. 'raw {msg.id} > file' writes the whole text.]"
    return f"{_head(msg)}\n{body}"


def presence(peer: mail_identity.Peer | None) -> str:
    if peer is None or peer.last_seen_at is None:
        return "It has not used its mail yet."
    if not peer.listening:
        return f"It is not waiting for mail now (last seen {stamp(peer.last_seen_at)})."
    if peer.hold_seconds:
        return (
            f"It is waiting for mail and holds ordinary messages up to {peer.hold_seconds // 60} "
            "min. Urgent ones wake it at once."
        )
    return "It is waiting for mail and wakes for every message."
