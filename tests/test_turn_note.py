"""What a turn of Claude brought, in one line for the phone (kbcore.turn_note).

A stand-in for Ollama answers on a real port, because half of what matters here is who has the
card and how long a request waits. The scripts and the push are in tests/test_turn_note_push.py.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from kbcore import tool_calls, turn_note
from kbcore.config import settings
from kbcore.db import NIGHTLY_KEY, advisory_lock
from kbworker import consolidate

MESSAGE = (
    "**The backup ran, but the copy to the second disk failed.** It is full: 1,204 of 1,210 GB "
    "are used.\n\n"
    "| Step | State |\n|---|---|\n| Backup | done |\n\n"
    "- The first copy is complete – 48 GB.\n"
    "- I can clean up `old/` tonight.\n\n"
    "```sh\nrm -rf old/ # Shall I run this?\n```\n"
    "Shall I delete the copies from before March? Tell me if you want to see the list."
)
RESULT = "Backup ran, but the copy to the second disk failed: 1,204 of 1,210 GB used"
QUESTION = "Shall I delete the copies from before March?"
OPENING = "The backup ran, but the copy to the second disk failed."


class Ollama:
    """What it answers, what is on its card, and what it was asked."""

    def __init__(self) -> None:
        self.loaded: list[str] = []
        self.content = json.dumps({"result": RESULT, "question": QUESTION})
        self.status = 200
        self.seconds = 0.0
        self.may_answer = threading.Event()
        self.may_answer.set()
        self.asked: list[dict] = []

    def says(self, result: object, question: object = "") -> None:
        self.content = json.dumps({"result": result, "question": question})


@pytest.fixture()
def ollama(monkeypatch) -> Iterator[Ollama]:
    fake = Ollama()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _send(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            self._send(200, {"models": [{"name": name} for name in fake.loaded]})

        def do_POST(self) -> None:  # noqa: N802
            fake.asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            time.sleep(fake.seconds)
            fake.may_answer.wait(10)
            self._send(fake.status, {"message": {"content": fake.content}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "ollama_url", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(settings, "kb_turn_note_models", "big:12b, spare:14b")
    monkeypatch.setattr(turn_note.tool_calls, "note", lambda *_, **__: None)
    monkeypatch.setattr(turn_note, "_pass_is_running", lambda: False)
    yield fake
    fake.may_answer.set()
    server.shutdown()
    server.server_close()


def test_a_note_says_what_came_out_and_what_is_asked(ollama):
    assert turn_note.lines(MESSAGE) == [RESULT, f"Asks: {QUESTION}"]
    (asked,) = ollama.asked
    assert asked["model"] == "big:12b"
    assert asked["messages"][-1] == {"role": "user", "content": MESSAGE}
    assert asked["options"]["num_predict"] == turn_note.REPLY_TOKENS
    assert asked["think"] is False
    assert asked["format"]["required"] == ["result", "question"]


def test_switched_off_nothing_is_asked_and_nothing_said(ollama, monkeypatch):
    monkeypatch.setattr(settings, "kb_turn_note_models", " ")
    assert turn_note.lines(MESSAGE) == []
    assert not ollama.asked


@pytest.mark.parametrize(
    "message", ["", "  \n", "```\ncode only\n```", "| a | b |\n|---|---|", "—"]
)
def test_a_message_without_words_has_no_note(ollama, message):
    assert turn_note.lines(message) == []
    assert not ollama.asked


@pytest.mark.parametrize(
    "question",
    [
        "Do you want more detail?",  # its own idea
        "Shall I run this?",  # stands in code, which is no question to the user
        "",
        "?",
    ],
)
def test_a_question_that_claude_did_not_ask_is_left_out(ollama, question):
    ollama.says(RESULT, question)
    assert turn_note.lines(MESSAGE) == [RESULT]


@pytest.mark.parametrize(
    "copy",
    [
        "shall i delete the copies from before march",
        "**Shall I delete the copies from before March?**",
        "Shall I delete the copies from before Marsh?",
        QUESTION + " Tell me if you want to see the list.",
    ],
)
def test_a_question_that_was_copied_with_a_slip_is_shown_as_claude_wrote_it(ollama, copy):
    ollama.says(RESULT, copy)
    assert turn_note.lines(MESSAGE) == [RESULT, f"Asks: {QUESTION}"]


@pytest.mark.parametrize(
    ("sentence", "asks"),
    [
        ("You don't need to do anything right now.", False),
        ("You don\u2019t have to answer this one.", False),
        ("No action is needed from you.", False),
        ("Nothing else is needed here today.", False),
        ("You don't need to keep the list, but please name the disk.", True),
        ("If you do not need to keep them, shall I delete the copies?", True),
        ("Nothing else has changed: the plan waits for your yes.", True),
    ],
)
def test_that_nothing_is_needed_is_no_question(ollama, sentence, asks):
    ollama.says("The list is ready", sentence)
    shown = turn_note.lines(f"The list is ready. {sentence}")
    assert shown == ["The list is ready", f"Asks: {turn_note._line(sentence)}"][: 1 + asks]


def test_a_short_question_is_not_taken_from_another_sentence(ollama):
    said = "Once you say go ahead, I start with the larger disk. The list is ready. Go ahead now?"
    for copy in ("Go ahead now?", "go ahead"):
        ollama.says("The list is ready", copy)
        assert turn_note.lines(said) == ["The list is ready", "Asks: Go ahead now?"]


@pytest.mark.parametrize(
    ("message", "copy", "asks"),
    [
        # its own short question, and a statement with the same word
        ("The export runs. I will continue when it is done.", "Continue?", ""),
        ("The export is ready. I did not deploy it.", "Deploy it?", ""),
        ("The export is ready. You can delete the old one tonight.",
         "Can you delete the old one tonight?", ""),
        # a short one of Claude, and one with a link in it
        ("The export is ready. Proceed?", "Proceed?", "Proceed?"),
        ("The export is ready. Merge [PR 12](https://example.com/12)?",
         "Merge [PR 12](https://example.com/12)?", "Merge PR 12?"),
        # a request without a question mark, with one that the model has added
        ("The export is ready. Please check the last three rows.",
         "Please check the last three rows?", "Please check the last three rows."),
        # what stands before the question belongs to it, what stands behind it does not
        ("It is slow. There are two ways to fix this. Which one do you want? Both are cheap.",
         "There are two ways to fix this. Which one do you want? Both are cheap.",
         "There are two ways to fix this. Which one do you want?"),
        # two questions that stand apart, one of them with a slip
        ("Shall I merge it now? The tests are green. And may I delete the branch after that?",
         "Shall I merge it now? And may I delet the branch after that?",
         "Shall I merge it now? And may I delete the branch after that?"),
        # its own question behind a sentence of Claude
        ("The export is ready now. The branch is merged.",
         "The branch is merged. Do you want more detail?", ""),
        # too long for one line: then the question alone
        ("It is slow. " + "There are two ways to fix this here" * 5 + ". Which one do you want?",
         "There are two ways to fix this here" * 5 + ". Which one do you want?",
         "Which one do you want?"),
        # a piece of a sentence
        ("The plan is ready and waits for your yes.", "waits for your yes",
         "The plan is ready and waits for your yes."),
        ("The disk is full, so shall I delete the copies from before March?",
         "shall I delete the copies from before March?",
         "The disk is full, so shall I delete the copies from before March?"),
    ],
)  # fmt: skip
def test_the_question_is_the_one_that_claude_asked(ollama, message, copy, asks):
    ollama.says("The export is ready now", copy)
    assert turn_note.lines(message)[1:] == ([f"Asks: {asks}"] if asks else [])


@pytest.mark.parametrize(
    "result",
    [
        "All done.",  # says less than the first sentence
        "Import still fails: 14 of 3,020 rows have no date, nothing written",  # from the prompt
        "Login fixed after the session cookie was dropped",
        "Backup ran, the copy to the second disk failed: 1,240 of 1,210 GB used",  # a slip
        "",
        "...",
    ],
)
def test_a_result_that_is_not_of_this_message_gives_way_to_its_first_sentence(ollama, result):
    ollama.says(result, QUESTION)
    assert turn_note.lines(MESSAGE) == [OPENING, f"Asks: {QUESTION}"]


@pytest.mark.parametrize(
    ("result", "same"),
    [
        ("Backup ran, copy failed at 1204 of 1210 GB", True),  # without the commas
        ("Backup ran, first copy complete at 48GB", True),
        ("Backup ran, copy failed at 204 of 210 GB", False),  # a part of the numbers there
        ("Backup ran, 4 copies complete", False),
        ("Backup ran, first copy complete at 48.5 GB", False),
    ],
)
def test_a_number_stands_in_the_message_as_a_whole(ollama, result, same):
    ollama.says(result)
    assert turn_note.lines(MESSAGE) == [result if same else OPENING]


@pytest.mark.parametrize(
    ("result", "message"),
    [
        ("Release v2.3 tested in 14 min", "Release v2.3.1 was tested, it took 14min."),
        ("Port 8324 is open again", "The port (:8324/tcp) is open again."),
        ("Runs from 12:15 to 13:45", "It runs from 12:15:00 on until 13:45."),
        ("Costs 1,250.50 dollars", "The costs are $1250.50 for the year in dollars."),
    ],
)
def test_a_number_may_stand_beside_letters_and_marks(result, message):
    assert turn_note._of(result, message)


@pytest.mark.parametrize(
    ("result", "same"),
    [
        ("The nightly backup failed 25 times", False),  # the day of a date
        ("The nightly backup failed 15 times", False),  # the minutes of a time
        ("The nightly backup failed 3 times", False),  # of the version
        ("The nightly backup failed 5 times", False),  # of 48.5
        ("The nightly backup failed 48 times", False),
        ("The nightly backup failed on 2026-12-25 at 12:15", True),
        ("The nightly backup failed on 2026-12-24", False),
        ("The nightly backup failed 7 times", True),  # at the end of a sentence
        ("The nightly backup failed 14 times", True),  # in front of a comma
    ],
)
def test_a_piece_of_a_date_or_of_a_time_is_no_number_of_the_message(result, same):
    message = (
        "The nightly backup failed on 2026-12-25 at 12:15 with v2.3.1, after 48.5 GB. It has "
        "failed 14, not 13 times this year; last month it was 7."
    )
    assert turn_note._of(result, message) == same


def test_the_words_may_change_their_ending(ollama):
    ollama.says("Copying to the second disk fails; the backups are complete")
    assert turn_note.lines(MESSAGE) == [
        "Copying to the second disk fails; the backups are complete"
    ]


@pytest.mark.parametrize("content", ["", "no JSON", "[]", '{"result": "x"}', "null"])
def test_an_answer_that_nobody_can_read_leaves_the_first_sentence(ollama, content):
    ollama.content = content
    assert turn_note.lines(MESSAGE) == [OPENING]


def test_without_a_model_the_last_sentence_may_be_the_question(ollama):
    """Of 115 real messages 4 end like that, and each of them asked its user."""
    ollama.status = 500
    message = f"{OPENING} It is full. {QUESTION}"
    assert turn_note.lines(message) == [OPENING, f"Asks: {QUESTION}"]
    assert turn_note.lines(f"{message}\n\n```\nls old/\n```") == [OPENING, f"Asks: {QUESTION}"]
    ollama.status = 200
    ollama.says(RESULT, "")
    assert len(turn_note.lines(message)) == 1, "a model has read all of it"


def test_a_model_that_fails_leaves_the_first_sentence(ollama):
    ollama.status = 500
    assert turn_note.lines(MESSAGE) == [OPENING]


def test_a_model_that_is_too_slow_leaves_the_first_sentence(ollama, monkeypatch):
    monkeypatch.setattr(settings, "kb_turn_note_seconds", 1.0)
    ollama.seconds = 3.0
    begin = time.monotonic()
    assert turn_note.lines(MESSAGE) == [OPENING]
    assert time.monotonic() - begin < 2.5


def test_notes_do_not_queue_up(ollama, monkeypatch):
    """The second one waits for its turn, but not for ever: its push is waiting as well."""
    monkeypatch.setattr(settings, "kb_turn_note_seconds", 1.0)
    with turn_note._one_at_a_time:
        begin = time.monotonic()
        assert turn_note.lines(MESSAGE) == [OPENING]
        assert 0.4 < time.monotonic() - begin < 1.5
    assert not ollama.asked
    assert turn_note.lines(MESSAGE) == [RESULT, f"Asks: {QUESTION}"]


def test_a_crowd_of_notes_leaves_the_server_its_threads(ollama):
    """Each one that waits for the model holds one of them, and so does every prompt."""
    with turn_note._one_at_a_time:
        waiting = [
            threading.Thread(target=turn_note.lines, args=(MESSAGE,), daemon=True) for _ in range(4)
        ]
        for thread in waiting:
            thread.start()
        time.sleep(0.3)
        begin = time.monotonic()
        assert turn_note.lines(MESSAGE) == [OPENING]
        assert time.monotonic() - begin < 1
    for thread in waiting:
        thread.join(10)
    assert len(ollama.asked) == 4
    assert turn_note.lines(MESSAGE)[0] == RESULT, "the places are free again"


def test_a_model_server_that_hangs_does_not_hold_the_push(ollama, monkeypatch):
    monkeypatch.setattr(settings, "kb_turn_note_seconds", 0.5)
    monkeypatch.setattr(turn_note.httpx.Client, "get", _hangs)
    begin = time.monotonic()
    assert turn_note.lines(MESSAGE) == [OPENING]
    assert time.monotonic() - begin < 1.5


def _hangs(_client: object, url: str, timeout: float) -> None:
    time.sleep(timeout)
    raise httpx.ReadTimeout(url)


def test_neither_the_message_nor_the_note_is_logged(ollama, caplog):
    caplog.set_level(logging.DEBUG)
    turn_note.lines(MESSAGE)
    ollama.content = "no JSON"
    turn_note.lines(MESSAGE)
    ollama.loaded = ["judge:27b"]
    turn_note.lines(MESSAGE)
    assert "judge:27b has the card" in caplog.text
    assert not re.search("backup|disk|copies|March", caplog.text)


def test_it_is_off_until_the_owner_names_a_model():
    fresh = type(settings).model_fields
    assert fresh["kb_turn_note_models"].default == ""
    assert fresh["kb_turn_note_seconds"].metadata[1].le == 25, "kb-mail.sh gives up after 27"


def test_a_model_that_is_on_the_card_is_taken_before_the_first(ollama):
    ollama.loaded = ["spare:14b"]
    turn_note.lines(MESSAGE)
    assert [a["model"] for a in ollama.asked] == ["spare:14b"]


def test_another_model_at_work_is_not_thrown_off_the_card(ollama):
    ollama.loaded = ["judge:27b"]
    assert turn_note.lines(MESSAGE) == [OPENING]
    assert not ollama.asked


def test_a_note_never_asks_for_a_model_between_two_models_of_the_nightly_pass(ollama, monkeypatch):
    """For some seconds none is on the card then. The note's request stood first in the queue of
    Ollama, nobody took it out, and the pass waited behind it for 28 and for 52 minutes."""
    monkeypatch.setattr(turn_note, "_pass_is_running", lambda: True)
    assert turn_note.lines(MESSAGE) == [OPENING] and not ollama.asked
    ollama.loaded = ["spare:14b"]
    assert turn_note.lines(MESSAGE)[0] == RESULT, "with a model of the list there it is no matter"


def test_a_note_does_not_keep_a_model_of_somebody_else_on_the_card(ollama):
    """Each note named a time to stay. That took back the word of the pass that this model may
    go, so its next model waited for ten minutes after every note."""
    ollama.loaded = ["spare:14b"]
    turn_note.lines(MESSAGE)
    ollama.loaded = []
    turn_note.lines(MESSAGE)
    there, new = ollama.asked
    assert "keep_alive" not in there and new["keep_alive"] == settings.kb_llm_keep_alive


def test_the_lock_of_the_nightly_pass_tells_that_it_runs(kb):
    with advisory_lock(NIGHTLY_KEY) as held:
        assert held and turn_note._pass_is_running()
    assert not turn_note._pass_is_running()
    assert consolidate.ADVISORY_KEY == NIGHTLY_KEY


def test_the_embedder_makes_room(ollama, monkeypatch):
    monkeypatch.setattr(settings, "kb_embed_model", "embed")
    ollama.loaded = ["embed:latest"]
    assert turn_note.lines(MESSAGE)[0] == RESULT


def test_the_request_does_not_make_ollama_load_its_model_again(ollama):
    """Ollama starts a model anew for another window, number of threads or share of the card. The
    pass sets the window alone (kbcore.llm_caps)."""
    turn_note.lines(MESSAGE)
    options = ollama.asked[0]["options"]
    assert options["num_ctx"] == settings.kb_llm_num_ctx
    assert options.keys() <= {"num_ctx", "num_predict", "temperature", "seed"}
    assert ollama.asked[0]["keep_alive"] == settings.kb_llm_keep_alive


def test_a_secret_reaches_neither_the_model_nor_the_phone(ollama):
    token = "ghp_" + "0" * 36
    said = f"The key {token} works again. All is well."
    ollama.content = "no JSON"
    note = turn_note.lines(said)
    assert token not in json.dumps(ollama.asked)
    assert token not in " ".join(note) and note[0].startswith("The key")


@pytest.mark.parametrize(
    "said",
    [
        "The test box is up again, the password is horsebattery.",
        "Log in as root with changeme-2 and look at the valve.",
        "The code of the door is 4711.",
    ],
)
def test_a_locked_phone_shows_no_login(ollama, said):
    """In plain words the filter for secrets lets it pass, because a note may need it."""
    login = "(holds a login: see the session)"
    ollama.says(said, "")
    assert turn_note.lines(f"{OPENING} {said}") == [login]
    ollama.says(OPENING, said)
    assert turn_note.lines(f"{OPENING} {said}") == [OPENING, f"Asks: {login}"]
    ollama.status = 500
    assert turn_note.lines(f"{said} {OPENING}") == [login]


def test_the_question_behind_a_long_block_of_code_is_found(ollama):
    """Cut in its middle, the block took the question with it, or gave one of its own."""
    ask = "Shall I delete these copies as well?"
    ollama.says("The backup ran, but the copy to the second disk failed", ask)
    before, after = "It is full. " * 30, "They are old. " * 20
    for lines in (70, 400):
        code = "# Shall I run this one now?\nrm old/copy.dump\n" * lines
        message = f"{OPENING} {before}\n\n```sh\n{code}```\n\n{after}{ask}"
        assert turn_note.lines(message)[1:] == [f"Asks: {ask}"]
        assert "rm old" not in ollama.asked[-1]["messages"][-1]["content"]
    short = f"{OPENING}\n```sh\nrm old/copy.dump\n```\n{ask}"
    turn_note.lines(short)
    assert ollama.asked[-1]["messages"][-1]["content"] == short, "code says what was done, too"


def test_a_long_message_is_read_at_both_ends(ollama):
    long = "The first word. " + "Something else happened here. " * 400 + "The last word."
    turn_note.lines(long)
    sent = ollama.asked[0]["messages"][-1]["content"]
    assert sent.startswith("The first word.") and sent.endswith("The last word.")
    assert len(sent) < turn_note.HEAD + turn_note.TAIL + 20


@pytest.mark.parametrize(
    ("message", "opening"),
    [
        ("Here is where we stand:\n\n| a |\n|---|\n\nAll tests are green, nothing is left open.",
         "Here is where we stand: [...] All tests are green, nothing is left open."),
        ("The deploy failed with this error:\n```\nno space\n```\nThe database is untouched.",
         "The deploy failed with this error: [...] The database is untouched."),
        ("The deploy failed with this error:\n- no space\n- no time", 
         "The deploy failed with this error: no space"),
        ("```\nls\n```\nYes.\n\n| a |\n|---|\n| b |\n\nThe pump runs again.",
         "Yes. [...] The pump runs again."),
        ("The state of the four pumps this morning:\n\n| a |\n|---|\n| b |",
         "The state of the four pumps this morning: [...]"),
        ("Yes. The pump runs again.", "Yes. The pump runs again."),
        ("**No, not yet.** The part arrives on Monday, and then I go on.",
         "No, not yet. The part arrives on Monday, and then I go on."),
        ("What is left:", "What is left:"),
        ("## Done\n\n1. The pump runs again since the valve was changed.",
         "Done: The pump runs again since the valve was changed."),
        ("See [the plan](docs/plan.md) for the 3 steps that are left to do here.",
         "See the plan for the 3 steps that are left to do here."),
        ("The copies from before March can go, they are all on the disk. \u00dcber 200 are left.",
         "The copies from before March can go, they are all on the disk."),
    ],
)  # fmt: skip
def test_the_first_sentence_says_something(message, opening):
    assert turn_note._opening(turn_note._pieces(message)) == opening


def test_a_line_is_short_and_plain_ascii():
    """KB 12885: on Windows one dash of another kind cost the whole push."""
    long = turn_note._line("The valve was changed again " * 9, turn_note.ASKS)
    assert len(long) <= turn_note.LINE_MAX and long.startswith("Asks: The valve")
    assert long.endswith("...") and not long.endswith(" ...")
    assert turn_note._line("x" * 500) == "x" * (turn_note.LINE_MAX - 3) + "..."


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Größe – „98 %“ → fertig… 3 × 4 ≥ 12", 'Grosse - "98 %" -> fertig... 3 x 4 >= 12'),
        ("The query takes 40 \u00b5s, 2½ hours less", "The query takes 40 us, 2 1/2 hours less"),
        ("about 10⁶ rows of 10⁻³ m²", "about 10^6 rows of 10^-3 m^2"),
        ("Restored rows ≠ expected rows", "Restored rows != expected rows"),
        ("Lint ✓, types ✓, tests ✗ on Windows", "Lint ok, types ok, tests failed on Windows"),
        ("✅ The tests pass 🎉", "The tests pass"),
        ("❌ Deploy", "failed Deploy"),
        ("40 °C for €5 at Łódź", "40 degC for EUR5 at Lodz"),
        ("47 kΩ or 47 k\u2126, ₹500, Δt of 3σ", "47 kOhm or 47 kOhm, Rs500, deltat of 3sigma"),
        ("build/* and __init__.py", "build/* and __init__.py"),  # plain already
        # What is left of these would say something else, so nothing is shown.
        ("Tests pass نہیں ہوئے، صرف 3", ""),
        ("Done, but 你好 failed", ""),
        ("It is √2 or \u226e 3", ""),
        ("✅ 🎉", ""),
        ("—", ""),
    ],
)  # fmt: skip
def test_no_sign_that_says_something_gets_lost(text, shown):
    assert turn_note._line(text) == shown


@pytest.mark.parametrize(
    ("line", "plain"),
    [
        ("64*1024 bytes, 2 * 3 pumps, **so** *on*", "64*1024 bytes, 2 * 3 pumps, so on"),
        ("**Done.** `make` ***ran***, _twice_ and __well__.", "Done. make ran, twice and well."),
        ("a_name and a* b*", "a_name and a b"),
        ("Delete `build/*` and `*_test.py`, not `__init__.py`?",
         "Delete build/* and *_test.py, not __init__.py?"),
        ("Delete build/* and **/*.py, or src/*.log?", "Delete build/* and **/*.py, or src/*.log?"),
        ("``a ` b_`` and `c", "a  b_ and c"),
    ],
)  # fmt: skip
def test_the_name_of_a_file_keeps_its_stars(line, plain):
    """To delete `build/` is another question than to delete `build/*`."""
    assert turn_note._unmarked(line) == plain


def test_the_question_about_some_files_names_them(ollama):
    message = f"{OPENING} Shall I delete `build/*` and keep `_old`?"
    ollama.says(OPENING, "Shall I delete `build/*` and keep `_old`?")
    assert turn_note.lines(message)[1] == "Asks: Shall I delete build/* and keep _old?"
    ollama.says("The copy to the second disk failed, `build/*` is **left**", "")
    assert turn_note.lines(message)[0] == "The copy to the second disk failed, build/* is left"


def test_a_result_that_a_phone_cannot_show_gives_way_to_the_first_sentence(ollama):
    ollama.says("The backup ran, but the copy to the second disk ہوئے")
    assert turn_note.lines(MESSAGE) == [OPENING]


def test_a_question_that_a_phone_cannot_show_is_told(ollama):
    """Or the title says that Claude has finished, while it waits."""
    asks = "Shall I delete the copies called 你好?"
    ollama.says(RESULT, asks)
    assert turn_note.lines(f"{MESSAGE}\n{asks}") == [RESULT, "Asks: (see the session)"]


def test_a_monstrous_message_is_read_in_no_time(ollama):
    """Also when the model copies as much of it as it may."""
    marks = ("`" * 90_000, "a" + "_" * 90_000 + "b", "a" + "*" * 90_000 + "b", "` `` ``` " * 9_000)
    runs = "".join("`" * n + " " for n in range(1, 340))
    words = ("a" * 90_000, "[" * 90_000, "``` " * 30_000, "* " * 50_000, "a. " * 40_000)
    for piece in (*words, *marks, runs):
        for copy in ("some question that nobody asked, ever?", "a" * 1_000, piece[:600]):
            ollama.says(copy, copy)
            begin = time.monotonic()
            turn_note.lines(piece)
            assert time.monotonic() - begin < 2


def test_half_a_sign_in_a_message_costs_no_note(ollama):
    """A cut in the middle of an emoji. No program can send that as UTF-8."""
    assert turn_note.lines(f"{MESSAGE} \ud83d")[0] == RESULT


def test_a_key_that_is_cut_at_the_end_is_left_out(ollama):
    """Without its last character the filter does not know it."""
    before = ("The pump runs again. " * 3_000)[: turn_note.MESSAGE_MAX - 40] + " "
    turn_note.lines(before + "ghp_" + "0" * 36)
    (asked,) = ollama.asked
    assert "ghp_" not in asked["messages"][-1]["content"]


def test_each_note_is_counted_and_what_no_model_wrote_as_well(kb, ollama, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(settings, "kb_turn_note_models", "big:12b")
    monkeypatch.setattr(turn_note, "_ask", lambda *_: {"result": RESULT, "question": ""})
    turn_note.lines(MESSAGE)
    monkeypatch.setattr(turn_note, "_ask", lambda *_: [])
    turn_note.lines(MESSAGE)
    assert {u.tool: (u.calls, u.errors) for u in tool_calls.usage()} == {"turn_note": (2, 1)}
