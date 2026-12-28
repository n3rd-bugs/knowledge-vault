"""Amounts of money that a project does not want to have in the KB (kbcore.scrub_amounts)."""

from __future__ import annotations

import json
import time

import pytest

from kbcore import db, ingest, ingest_queue, scrub_amounts
from kbcore.config import settings
from kbcore.items import get_item
from kbcore.scrub_amounts import MARK
from kbcore.search import search
from kbcore.session_records import answered, records
from kbcore.supersede import supersede
from kbworker import answers, sessions


@pytest.fixture(autouse=True)
def _setting(monkeypatch) -> None:
    monkeypatch.setattr(settings, "kb_amounts_out", "Desk, acme")


@pytest.mark.parametrize(
    ("said", "stored"),
    [
        ("Rs +12,345", "Rs X"),
        ("PKR -1,234.50 and PKR12,000", "PKR X and PKRX"),
        ("12,345 rupees, 500rs, 12,345/- rupees, 5,000+ PKR", "X rupees, Xrs, X rupees, X PKR"),
        ("Rs 1.2 lakh, Rs12k, 3 crore rupees", "Rs X, RsX, X rupees"),
        ("50 thousand rupees, 3 Lakh rupees, Rs 1.2L", "X rupees, X rupees, Rs X"),
        ("5 lakh 20 thousand rupees, Rs 2 crore and 50 lakh", "X rupees, Rs X"),
        ("\u20a8 5,000, 5,000\u20a8, \u20b95,000", "\u20a8 X, X\u20a8, \u20b9X"),
        ("lost Rs. 7,500 on 3 trades", "lost Rs. X on 3 trades"),
        ("i lost rs 5000 today, 7500 rs yesterday", "i lost rs X today, X rs yesterday"),
        ("the Rs 5,000 day limit, a Rs 500 trade", "the Rs X day limit, a Rs X trade"),
        ("I lost rs5000, a PKR 500 loss, 5kRs", "I lost rsX, a PKR X loss, XRs"),
        ("Rs 1\u202f250.75, 1\u202f250.75 PKR, -5,000  PKR today", "Rs X, X PKR, X  PKR today"),
        # more than one number
        ("Rs 1 lakh 25,000, 1 - 2 lakh rupees, Rs 1 - 2 lakh", "Rs X, X rupees, Rs X"),
        ("PKR 5,000 to 7,500, 20,000-30,000 rupees", "PKR X, X rupees"),
        ("Rs 1,250/2,500/3,000, PKR5000-7500, Rs 5k - 7k", "Rs X, PKRX, Rs X"),
        ("between 50,000 and 60,000 rupees, +50 to +300 rupees", "between X rupees, X rupees"),
        # with something between the word and its number
        ("**Rs** 9,999, net (PKR): \u22121,250", "**Rs** X, net (PKR): X"),
        ("**5,000** PKR, Rs **5,000**, 5,000 (PKR)", "**X** PKR, Rs **X**, X (PKR)"),
        ("Net: <b>-7,500</b> PKR, _Rs 5,000_, (7,500) PKR", "Net: <b>X</b> PKR, _Rs X_, (X) PKR"),
        (
            "Net PKR (28 Dec): -7,500, P&L (PKR) 2026-12-28: 5",
            "Net PKR (28 Dec): X, P&L (PKR) 2026-12-28: X",
        ),
        ("\x1b[31mRs -5,000\x1b[0m \x1b[32m+900 PKR", "\x1b[31mRs X\x1b[0m \x1b[32mX PKR"),
        ("The end.\nRs 5\n\t4,000 PKR", "The end.\nRs X\n\tX PKR"),
        (
            "P&L (PKR) \u2014 \u22127,500, P&L (rs): -5, P&L+5,000 PKR",
            "P&L (PKR) \u2014 X, P&L (rs): X, P&L+X PKR",
        ),
        (
            "PKR (28-Dec-2026): 5, PKR 2026-12-28 12:30: 5",
            "PKR (28-Dec-2026): X, PKR 2026-12-28 12:30: X",
        ),
        ("The end.\\nRs 5\\n4,000 PKR\\t\\u22127", "The end.\\nRs X\\nX PKR\\t\\u22127"),
        ("net PKR\\t-7, \\u20a8 \\u22127,500", "net PKR\\tX, \\u20a8 X"),
        # tables
        (
            "| Net PKR | -1,234 |\n\u2502 PKR \u2502 5 \u2502",
            "| Net PKR | X |\n\u2502 PKR \u2502 X \u2502",
        ),
        ("| -7,500 | PKR |\n0  gold  -7500.0  PKR", "| X | PKR |\n0  gold  X  PKR"),
        ("trade,PKR,-1234\n4215.30,2900.00,PKR", "trade,PKR,X\n4215.30,X,PKR"),
        (f"{'Net PKR':<40}{-7500:>12,.0f}", f"{'Net PKR':<46}X"),
        ("| 14.5 | PKR | -2,900 |\n| -7,500 | PKR | 14 |", "| 14.5 | PKR | X |\n| X | PKR | 14 |"),
        # programs and their output
        ("net_pkr = -1234.5600000000002, a_pkr = -2.95e3", "net_pkr = X, a_pkr = X"),
        ("a_pkr = [0, -2500], b_pkr = [ -200, None ]", "a_pkr = [X], b_pkr = [X]"),
        ("trade,PKR, -1234, ('PKR',-900)", "trade,PKR, X, ('PKR',X)"),
        ("net_pkr=-1200 --loss-pkr 500", "net_pkr=X --loss-pkr X"),
        ('{"pnlPkr":-1,"lossRs": 77,"PKR":"-9"}', '{"pnlPkr":X,"lossRs": X,"PKR":"X"}'),
        ('{\\"pnl_pkr\\": -1234, \\"points\\": 14}', '{\\"pnl_pkr\\": X, \\"points\\": 14}'),
        ("{points:14,rupees:900}, ['PKR', -900]", "{points:14,rupees:X}, ['PKR', X]"),
        (
            "{'net_pkr': np.float64(-7.5), 'all_pkr': [-5, 2.5]}",
            "{'net_pkr': np.float64(X), 'all_pkr': [X]}",
        ),
        ("LIMIT_PKR = 10_000, max_pkr: float = 1.5", "LIMIT_PKR = X, max_pkr: float = X"),
        (
            'getenv("LIMIT_PKR", "10000"), min_pkr = Field(default=5)',
            'getenv("LIMIT_PKR", "X"), min_pkr = Field(default=X)',
        ),
        # what stands beside the amount is no amount
        ("-7,500 PKR (-40 points)", "X PKR (-40 points)"),
        ("5,000 rupees (3 trades) = 40", "X rupees (3 trades) = 40"),
        ("SL 4,201.00 (Rs 2,860), 3 (PKR -1,250)", "SL 4,201.00 (Rs X), 3 (PKR X)"),
        ("Trade 3 Rs -5,000, 3/5 PKR 5,000, 14.5\tRs 9", "Trade 3 Rs X, 3/5 PKR X, 14.5\tRs X"),
        ("Rs 5,000 - 14 points, 12:30 Rs -1,250", "Rs X - 14 points, 12:30 Rs X"),
        ("Rs -7,500 \u2014 3 losses, Rs 5,000 - 4 of 7", "Rs X \u2014 3 losses, Rs X - 4 of 7"),
        ("Trade 3 \u2014 5,000 PKR, Rs 5,000 - 28 Dec", "Trade 3 \u2014 X PKR, Rs X - 28 Dec"),
        ("| 14.5 | Rs 2,900 | 5,000 PKR | 14 |", "| 14.5 | Rs X | X PKR | 14 |"),
        ("5000 Rs 3 trades, PKR \u22125,000 (\u22122.5 %)", "X Rs 3 trades, PKR X (\u22122.5 %)"),
        ("28/12/2026 Rs 5,000, 28-12-2026 PKR -1,250", "28/12/2026 Rs X, 28-12-2026 PKR X"),
        ("5,000 PKR 3 of 7, 5,000 PKR 7,500", "X PKR 3 of 7, X PKR X"),
        ("SL 4,201 (PKR): -2,860, Trade 3 PKR,2000", "SL 4,201 (PKR): X, Trade 3 PKR,X"),
        ("Trade #3 PKR: -5,000, Trade #3 (PKR) -5,000", "Trade #3 PKR: X, Trade #3 (PKR) X"),
        ("| 14.5 | PKR | +50 |, | -50 | PKR | 3 |", "| 14.5 | PKR | X |, | X | PKR | 3 |"),
        ("PKR 3,000 - 120 pips, Rs 5,000 / 200 shares", "PKR X - 120 pips, Rs X / 200 shares"),
        ("PKR 12:30:15 = -2,500, 28 Dec 2026 PKR 9", "PKR 12:30:15 = X, 28 Dec 2026 PKR X"),
        ("Rs 5,000 - 1,250 points", "Rs X - 1,250 points"),
    ],
)
def test_the_number_beside_the_money_goes(said, stored):
    stored = stored.replace("X", MARK)
    assert scrub_amounts.out("desk", said) == stored
    assert scrub_amounts.out("desk", stored) == stored, "a second time changes nothing"
    assert scrub_amounts.out("other", said) == said


@pytest.mark.parametrize(
    "said",
    [
        "+14.5 points at 4,215.30 on 2026-12-28, 12:30 PKT, 3 trades",
        "P&L in PKR 2026-12-28, PKR 28/12/2026, 2026.12.28 PKR, 2026/12/28 PKR, PKR 12:30",
        "RS-485 and RS485 at 9600, registers rs1 and rs2, 24 hrs 12 min, RS256",
        "src/main.rs:42 and lib.rs:7:3, rs = 1.5, 12 users, 5 errors, attrs=5, userRsvp: 5",
        "USD/PKR 278.50, USDPKR 278.5, usd_pkr=278, usd_to_pkr: 278, PKR (2.5%), PKR 14 points",
        "USD to PKR: 279.75, USD / PKR 279.75, USDT/PKR 281.40, Dec 28, 2026 PKR, PKR 12:30:15",
        "the rupee figures of 3 days, in PKR, 14 trades, points: 14, rupees:",
        "P&L in PKR (1,250 points), PKR 1,200%, pkr_trades: 3, pkr_id = 42, PKR_RATE = 278.5",
        "toolu_014Rs7xK9 and req_9pkr5, AB+Rs5x/7Rs77",
        "| day | PKR |\n| Mon | 5,000 |",
        "pnl_pkr >= 0 and pnl_pkr[-1] and pnl_pkr[-5:] and df['pnl_pkr'][-1] and net PKR -0.00",
        "round(pnl_pkr,2) and round(pnl_pkr, 2) and round(df['pnl_pkr'],2) and df['PKR'][-1]",
        "P&L in Rs (3 trades), 1 USD = 278.50 PKR, USDT to PKR: 281.50, pkr_per_usd = 278.5",
        "{'Net PKR':<20}{net_pkr:>12,.0f}{net_pkr:.2f}{net_pkr:12.2f}",
    ],
)
def test_every_other_number_stays(said):
    assert scrub_amounts.out("desk", said) == said


def test_the_setting_knows_a_project_in_any_spelling_and_all_of_them(monkeypatch):
    assert scrub_amounts.out("DESK", "Rs 5") == f"Rs {MARK}"
    assert scrub_amounts.out(None, "Rs 5") == "Rs 5"
    monkeypatch.setattr(settings, "kb_amounts_out", "*")
    assert scrub_amounts.out("other", "Rs 5") == f"Rs {MARK}"
    monkeypatch.setattr(settings, "kb_amounts_out", " , ")
    assert scrub_amounts.out("desk", "Rs 5") == "Rs 5"
    assert scrub_amounts.logged("Rs 5") == "Rs 5"


def test_an_odd_text_holds_up_nobody():
    half = 500_000
    began = time.process_time()
    signs = ("1", "1,", "Rs ", 'PKR"', "1-", "rupees", '"', "Rs1 to ", "_rs", "pkr_", "PKR | ")
    for text in (*(sign * half for sign in signs), "Rs" + " " * half):
        scrub_amounts.out("desk", text)
    assert time.process_time() - began < 30


# --- a conversation -------------------------------------------------------------


def _line(text: str, **more) -> str:
    said = {"role": "assistant", "content": [{"type": "text", "text": text}]}
    return json.dumps({"type": "assistant", "message": said, "uuid": "a-5", **more})


def _stored(queue_id: int) -> tuple[str, dict]:
    with db.connect() as conn:
        return conn.execute(
            "SELECT content, meta FROM ingest_queue WHERE id = %s", (queue_id,)
        ).fetchone()


def test_a_conversation_is_stored_without_them_and_its_lines_stay_whole(kb):
    result = {"PKR": -1234, "points": 14, "out": 'net "PKR": -99', "fee": "Rs5", "tax_pkr": "-9"}
    result |= {"rs": 0.87, "days_pkr": [-5, 700], "The stop is Rs 5. How many trades?": "9"}
    result |= {"How much may it lose, in PKR?": "9,000"}
    result |= {"id": "Rs 5", "Rs 500": "won", "Rs 700": "lost", "pkr_trades": 3, "a_pkr": 0}
    result |= {"b_pkr": "-5,000 (-2.5%)", "How many trades hit the PKR limit?": "3"}
    picture = {"type": "base64", "data": "AB+Rs5/Rs77"}
    lines = [
        _line("The day is over.\nRs 1,500 lost on 2 trades, 14 points.", toolUseResult=result),
        _line("Nothing about money:  5,000 \u20ac"),
        _line("See the picture", toolUseResult=picture),
        "half a line, Rs 9,000",
    ]
    said = "\n".join(lines)
    content, meta = _stored(ingest_queue.enqueue("desk", said, source_uri="session:s1").id)
    after = content.split("\n")
    assert after[1:3] == lines[1:3], "a line without an amount stays as it is, to the letter"
    assert after[3] == f"half a line, Rs {MARK}"
    first = next(records(content.encode()))
    text = f"The day is over.\nRs {MARK} lost on 2 trades, 14 points."
    assert first["message"]["content"][0]["text"] == text
    assert first["toolUseResult"] == {
        "PKR": MARK,
        "points": 14,
        "out": f'net "PKR": {MARK}',
        "fee": f"Rs{MARK}",
        "tax_pkr": MARK,
        "rs": 0.87,
        "days_pkr": [MARK, MARK],
        f"The stop is Rs {MARK}. How many trades?": "9",
        "How much may it lose, in PKR?": MARK,
        "id": "Rs 5",
        f"Rs {MARK}": "won",
        f"Rs {MARK} (12)": "lost",
        "pkr_trades": 3,
        "a_pkr": 0,
        "b_pkr": f"{MARK} (-2.5%)",
        "How many trades hit the PKR limit?": "3",
    }
    assert meta["amounts"] == 13 and "redactions" not in meta

    said = _line("You lost Rs 7,500.")
    other, meta = _stored(ingest_queue.enqueue("other", said, source_uri="session:s2").id)
    assert other == said and "amounts" not in meta


@pytest.mark.parametrize("queue", [True, False])
def test_nor_does_a_transcript_of_this_server(kb, monkeypatch, tmp_path, queue):
    """Its words are put together before they are stored, and an answer stands on a line of its
    own then."""
    question = "How much may it lose, in PKR?"
    dialog = {"questions": [{"question": question}], "answers": {question: "9,000"}}
    chat, seen = tmp_path / "chat.jsonl", []
    said = {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}
    answer = json.dumps({"type": "user", "message": said, "toolUseResult": dialog})
    chat.write_text(_line("You lost Rs 7,500.") + "\n" + answer + "\n")
    monkeypatch.setattr(sessions, "read_windows", lambda text, *a, **k: seen.append(text) or (0, 0))
    sessions.ingest_session(chat, project="desk", queue=queue)
    if queue:
        with db.connect() as conn:
            seen = conn.execute("SELECT content FROM ingest_queue").fetchone()
    assert f"You lost Rs {MARK}." in seen[0] and f"Answer: {MARK}" in seen[0]
    assert "7,500" not in seen[0] and "9,000" not in seen[0]


def test_a_line_that_nobody_can_read_through_stays_whole():
    deep = '{"pnl_pkr":-900,"x":' + "[" * 5000 + "]" * 5000 + "}"
    clean, _n = scrub_amounts.from_lines("desk", deep)
    assert clean == deep or json.loads(clean)["pnl_pkr"] == MARK


def test_a_document_that_is_to_be_read_keeps_them(kb):
    text = "The limit of a day is Rs 5,000."
    row = ingest_queue.enqueue("desk", text, source_uri="doc://desk/limits.md")
    assert _stored(row.id)[0] == text


@pytest.mark.parametrize(("at_first", "later"), [("", "desk"), ("desk", ""), ("desk", "desk")])
def test_a_piece_that_is_sent_again_is_known_whatever_the_setting_says(
    kb, monkeypatch, at_first, later
):
    said = _line("You lost Rs 7,500.")
    monkeypatch.setattr(settings, "kb_amounts_out", at_first)
    first = ingest_queue.enqueue("desk", said, source_uri="session:s1")
    with db.transaction() as conn:
        conn.execute("UPDATE ingest_queue SET status = 'extracted' WHERE id = %s", (first.id,))
    monkeypatch.setattr(settings, "kb_amounts_out", later)
    for project in ("desk", "other"):
        again = ingest_queue.enqueue(project, said, source_uri="session:s1")
        assert again.id is None, project


def test_a_dialog_whose_options_read_the_same_gets_no_wrong_meaning():
    """Without their amounts two options, or two questions, can have the same words."""

    def dialog(*labels: str) -> dict:
        about = ["the bot stops early", "the bot accepts big swings"]
        options = [{"label": n, "description": d} for n, d in zip(labels, about, strict=True)]
        asked = [{"question": "Which limit?", "options": options, "multiSelect": False}]
        return {"questions": asked, "answers": {"Which limit?": labels[1]}}

    (clear,) = answered(dialog("Rs 5,000 (Recommended)", "Rs 20,000"))
    assert clear.meanings == ("the bot accepts big swings",)
    stored = json.loads(scrub_amounts.from_lines("desk", json.dumps(dialog("Rs 5", "Rs 20")))[0])
    (said,) = answered(stored)
    assert said.answer == f"Rs {MARK}" and said.meanings == () and not said.typed

    two = {"questions": [{"question": "Is Rs 5 enough?"}, {"question": "Is Rs 9 enough?"}]}
    two["answers"] = {"Is Rs 5 enough?": "No", "Is Rs 9 enough?": "Yes"}
    assert [a.answer for a in answered(two)] == ["No", "Yes"]
    assert answered(json.loads(scrub_amounts.from_lines("desk", json.dumps(two))[0])) == []


def test_an_answer_about_another_amount_does_not_replace_the_first_one():
    """Without their amounts the two questions are the same."""

    def key(limit: str, answer: str) -> str:
        question = f"Raise the stop to {limit}?"
        options = [{"label": "Yes"}, {"label": "No"}]
        asked = {"questions": [{"question": question, "options": options}]}
        asked["answers"] = {question: answer}
        (said,) = answered(json.loads(scrub_amounts.from_lines("desk", json.dumps(asked))[0]))
        return answers._key(said)

    assert key("Rs 10,000", "No") != key("Rs 7,500", "Yes")
    assert key("14 points", "No") == key("14 points", "Yes"), "the later one counts"


# --- a note, and the log ----------------------------------------------------------


def test_a_note_that_a_session_saves_is_stored_without_them(kb):
    said = ("Stop after PKR 5,000", "The day ends at a loss of 5,000 rupees or 40 points.")
    item = ingest.ingest("desk", "note", *said, kind="chat", tags=["loss:Rs 500", "lang:python"])
    found = get_item(item)
    assert set(found.tags) == {f"loss:Rs {MARK}", "lang:python"}
    assert found.title == f"Stop after PKR {MARK}"
    assert found.body == f"The day ends at a loss of {MARK} rupees or 40 points."
    assert ingest.ingest("desk", "note", *said, kind="chat") is None, "the same note again"
    assert ingest.find_duplicate(*said) == item
    newer = supersede(item, new_body="It ends at Rs 9,000.", reason="from Rs 5,000 to Rs 9,000")
    assert get_item(newer).body == f"It ends at Rs {MARK}."
    assert get_item(item).supersede_reason == f"from Rs {MARK} to Rs {MARK}"


def test_a_document_stays_as_it_is(kb):
    text = "The limit of a day is Rs 5,000."
    item = ingest.ingest("desk", "spec", "Limits", text, kind="git", uri="git:desk/docs/limits.md")
    assert get_item(item).body == text


def test_a_logged_search_does_not_keep_them(kb):
    ingest.ingest("desk", "note", "Loss limit", "The limit of a day.")
    search("loss limit of Rs 5,000 a day")
    with db.connect() as conn:
        (query,) = conn.execute("SELECT query FROM access_log ORDER BY id DESC LIMIT 1").fetchone()
    assert query == f"loss limit of Rs {MARK} a day"
