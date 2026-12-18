"""kbrest.mail_text — how a session message is shown as plain text.

Every body line is shown behind ``| ``, so a message can never imitate the header of
another message or a line of the program around it. What the KB verified about a sender
(project/machine) is always shown apart from what the sender says it is (the label).
"""

from __future__ import annotations

from datetime import UTC, datetime

from kbcore import mail, mail_channels, mail_identity, mail_posts
from kbcore.mail_notice import KB_ADDRESS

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


def sender(msg: mail.Message | mail_posts.Post) -> str:
    if msg.from_address == KB_ADDRESS:
        return "the KB itself"
    return mail_identity.parse_address(msg.from_address).shown


def brief(msg: mail.Message) -> str:
    """One line, for a tool that reports every line it sees as an event."""
    proven, claimed = msg.from_address, "-"
    if proven != KB_ADDRESS:
        who = mail_identity.parse_address(proven)
        proven, claimed = who.verified, who.label or "-"
    place = f"channel={msg.channel} " if msg.channel else ""
    return (
        f"mail #{msg.id} no.{msg.seq} verified={proven} claimed={claimed} {place}"
        f"urgent={'yes' if msg.urgent else 'no'} subject={one_line(msg.subject)}"
    )


def older(msg: mail.Message) -> str:
    """One line for a message that was shown before and is not done yet."""
    mark = " · URGENT" if msg.urgent else ""
    return (
        f"#{msg.id} (no. {msg.seq}) from {sender(msg)}{_place(msg)} · "
        f"{stamp(msg.created_at)}{mark}: {one_line(msg.subject)}"
    )


def _place(msg: mail.Message) -> str:
    return f" in the channel {msg.channel}, post {msg.post_no}" if msg.channel else ""


def _head(msg: mail.Message) -> str:
    head = f"#{msg.id} (no. {msg.seq}) from {sender(msg)}{_place(msg)} · {stamp(msg.created_at)}"
    head += "" if msg.read_at else " · NEW"
    head += " · URGENT" if msg.urgent else ""
    head += f" · on the board until {stamp(msg.until_at)}" if msg.until_at else ""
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


def purpose(text: str) -> str:
    """What a session says it is there for, as the start of a line about it."""
    return f"{one_line(text).rstrip('.')}. " if text else ""


# ---------------------------------------------------------------- channels


def post_line(post: mail_posts.Post) -> str:
    mark = " · URGENT" if post.urgent else ""
    return (
        f"post {post.no} from {sender(post)} · until {stamp(post.until_at)}{mark}: "
        f"{one_line(post.subject)}"
    )


def posted(
    post: mail_posts.Post, again: bool, receivers: int, earlier: list[mail_posts.Post]
) -> str:
    who = "nobody else is in it yet" if not receivers else f"sent to {receivers} other session(s)"
    lines = [f"Post {post.no} in {post.channel}: {who}."]
    if again:
        lines = [f"Post {post.no} in {post.channel} was already sent; nothing was sent twice."]
    if post.until_at:
        lines.append(f"It stays on the board until {stamp(post.until_at)}.")
    if earlier:
        lines += ["On the board before yours:", *fit([post_line(p) for p in earlier], 8_000)]
    return "\n".join(lines)


def channel_text(channel: mail_channels.Channel, me: str) -> str:
    state = {"member": " (you are in it)", "asked": " (you asked to join; the owner decides)"}
    people = ", ".join(m.address for m in channel.members) or "nobody yet"
    return (
        f"{channel.name}{state.get(channel.state(me), '')}\n"
        f"  Purpose: {one_line(channel.purpose)}\n  In it: {people}"
    )


def board_text(channel: mail_channels.Channel, posts: list[mail_posts.Post]) -> str:
    lines = fit([post_line(p) for p in posts], DISPLAY_BYTES // 2)
    if len(posts) > len(lines):
        lines.append(f"... and {len(posts) - len(lines)} more")
    people = [f"  {m.address}: {purpose(m.purpose) or 'no purpose given'}" for m in channel.members]
    return "\n".join(
        [
            f"{channel.name}: {one_line(channel.purpose)}",
            *(lines or ["Nothing is on the board."]),
            "In the channel:",
            *fit(people, DISPLAY_BYTES // 3),
        ]
    )


def post_text(post: mail_posts.Post, readers: list[tuple[str, datetime | None]]) -> str:
    """One post in full, and who has read it."""
    head = f"{post.channel}, post {post.no} from {sender(post)} · {stamp(post.created_at)}"
    if post.taken_down_at:
        head += f" · taken down {stamp(post.taken_down_at)}"
    elif post.until_at:
        head += f" · on the board until {stamp(post.until_at)}"
    seen = [f"{who} {stamp(at)}" for who, at in readers]
    read = f"Read by: {', '.join(seen[:MAX_LINES]) or 'nobody else was in the channel'}"
    return f"{head}\n{read}\nSubject: {one_line(post.subject)}\n{quoted(post.body)}"
