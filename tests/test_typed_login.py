"""What somebody types into a question dialog: a login in it is hidden, a decision stays."""

from __future__ import annotations

import time

import pytest

from kbcore.typed_login import HIDDEN, asks_for_one, speaks_of_a_login, without_logins


def read(question: str, typed: str, header: str = "Choice", around: str = "") -> str:
    return without_logins(f"{header}\n{question}", around, typed)


@pytest.mark.parametrize(
    "typed",
    ["correct horse battery staple", "it is horsebattery", "acme / horsebattery", "ab1 ", "47-11"],
)
@pytest.mark.parametrize(
    "question",
    [
        "What is the password of the acme test account?",
        "I need a login to go on. What are the credentials for the test box?",
        "Please enter the PIN.",
        "Wie lautet das Passwort des Testkontos?",
    ],
)
def test_whatever_is_typed_to_a_question_for_the_login_itself_is_hidden(question, typed):
    """A password can be made of words, and then only the question tells it."""
    assert read(question, typed) == HIDDEN
    assert asks_for_one(question)


@pytest.mark.parametrize(
    ("question", "typed"),
    [
        ("What are the DB creds for the tests?", "acme / horse7battery"),
        ("What shall WEATHER_TOKEN be set to?", "horse7battery"),
        ("What is the value of DB_PASS?", "horse7battery"),
        ("What shall I write into botToken?", "horse7battery"),
        ("What is the code from your app?", "482 913"),
        ("What did the SMS say?", "it says 482913"),
        ("Which code does the page show?", "WDJB-MJHT"),
        ("What is the license key of the IDE?", "7KQ2-M4XT-99AB"),
        ("Shall I take the old password or a new one?", "horsebattery"),
        ("Which user shall I test with?", "acme / horse7battery"),
        ("Which user shall I test with?", "acme, Kennwort horsebattery"),
        ("Is there a guest network?", "yes, acme-guest / horse7battery"),
        ("Welchen WLAN-Schlüssel soll ich nehmen?", "horse7battery"),
        ("Wie ist der Zugang zum Testserver?", "acme / horse7battery"),
        ("Which box is it?", "the old one, log in as acme using horse7battery"),
        ("Which box is it?", "the old one, log in as root with changeme"),
        ("Which box is it?", "the old one, sign in with root / changeme"),
        ("Which box is it?", "the old one, user acme pass horsebattery"),
        ("Which box is it?", "the old one, the password is horsebattery"),
        ("Which box is it?", "the old one, password horsebattery"),
        ("Which box is it?", "the old one, the PIN of the phone is 4711"),
        ("Which box is it?", "the old one, its pin's 4711"),
        ("Which box is it?", "the old one, 4711 is the code"),
        ("Which box is it?", "second option. root pw there is still walnut"),
        ("Which mailbox?", "the second one, app password abcd efgh ijkl mnop"),
        ("Which creds shall I use?", "acme horsebattery"),
        ("The archive is encrypted. How should I open it?", "Nimbus 2 Porch (with the blanks)"),
        ("The disk is locked. What now?", "try 614-82-305"),
        ("The card is locked. What should I do?", "0361, then turn the question off"),
        ("The router asks for the login. What now?", "root, then Kx_94wobble"),
        ("The web page of the printer wants a login. What now?", "admin / tonerkarussell"),
        ("Which account shall send the mails?", "alerts@example.org / Pepper.88.mill"),
        ("Mit welchem Kundenkonto soll ich testen?", "kunde@example.com mit Blumenkohl"),
        ("Where shall the forecast come from?", "8e1f47b09ac2d35e6b70f4192dca583e, metric"),
        ("Which service shall it be?", "the second, mR8tYw3KpZ6vNq1XcJ9sLb4HdF7gAe2UoQ"),
    ],
)
def test_its_form_and_a_word_tell_a_login(question, typed):
    """The last two need no word at all: nobody types a long random string for anything else."""
    assert HIDDEN in read(question, typed)


def test_a_short_answer_with_a_login_is_hidden_from_its_first_word_on():
    """There is no sentence in it that could stay, and a name belongs to its password."""
    for typed in ("root, then Kx_94wobble", "try 614-82-305", "0361, then turn the question off"):
        assert read("The disk is locked and asks for the login. What now?", typed) == HIDDEN
    two = "second option. root pw there is still walnut"
    assert read("Which box is it?", two) == f"second option. {HIDDEN}"


@pytest.mark.parametrize(
    ("question", "typed"),
    [
        ("Who may write mail?", "every session with a token of the same project"),
        ("What is the password policy?", "twelve signs and no other rule"),
        ("What is the password of the test box?", "in the vault of the office"),
        ("Which password manager do we support?", "bitwarden"),
        ("What do we do with the password reset page?", "remove"),
        ("Where do we keep the API key?", "in the vault, never in the repository"),
        ("Where do the keys lie?", "in /etc/kb2/keys"),
        ("What do we store of a token?", "only its sha256"),
        ("Which token limit shall the model get?", "32768 for qwen3:14b"),
        ("How should people get in?", "with an OAuth2 login, no accounts of our own"),
        ("How long may a text be?", "5000 tokens: more does not fit"),
        ("Which model shall read it?", "gemma4:31b, it needs fewer tokens than qwen3:14b"),
        ("Which port has the login page?", "8323, as today"),
        ("Which address has the login page?", "https://kb.example.com/login2"),
        ("Which release do we ship?", "v2.1.0-rc1, the code of last week waits"),
        ("Which relay shall switch the pump?", "the one on pin 12 of the esp32s3"),
        ("What do we do with the user acme?", "leave it until 2026-12-31"),
        ("Which license shall the repo have?", "Apache-2.0"),
        ("Which error code do we return?", "4001 for a missing field, 4002 for a wrong one"),
        ("Which country code?", "0049"),
        ("How should the rows be found again?", "the primary key is project plus the day"),
        ("How do we call the new table?", "audit_log2 with a key on (project, at)"),
        ("How do we name the cache keys?", "user:{id}:v2"),
        ("Which header carries it?", "Authorization: Bearer, the token is never in the URL"),
        ("Which GPU for the jobs of the users?", "the RTX4090"),
        ("Which commit shall I take?", "3f2a9c14b7d05e8861aa0c9d2b7e4f1035c6d8e9"),
        ("Which disk is it?", "UUID=3b8e1c40-57fa-4d29-9c6e-a1705fd2b384"),
        ("Which password should the test database use?", "whatever docker-compose.yml has"),
        ("Which API key should the job use?", "a new one. I will put it into the settings myself"),
        ("How should the service store passwords?", "argon2id, m=65536 t=3 p=4"),
        ("What should I call the branch for the login bug?", "fix/token-refresh-SHOP-1742"),
        (
            "What should the variable for the key be called?",
            "PAYMENTS_API_KEY_V2, the old one goes",
        ),
        ("How long should the PIN of the app be?", "6, and a lock after 5 wrong tries"),
        ("Where does the password come from?", "generate it, write it to /etc/shop/db.env, 0600"),
        ("Which key should be allowed?", "only the one of build-03"),
        ("How should the colours be named?", "by purpose, blue-500 is #1F6FEB, a design token"),
        ("Which key opens the search?", "ctrl+k, and slash only outside of a text field"),
    ],
)
def test_a_decision_about_logins_stays(question, typed):
    assert read(question, typed) == typed


@pytest.mark.parametrize("question", ["What should I do next?", "Is there anything else?"])
@pytest.mark.parametrize(
    "typed",
    [
        "Skip test_import_v2 for now, the drive is full and it takes the whole night. "
        "When it is empty again, look at the access times first.",
        "Finish the export first. The code of the import can wait until 2027.",
        "Keep port 8321 for the tools, and do not change the code of the hooks for that.",
        "Name it audit_log2. One row for each change, the newest first, without the old values, "
        "and only the owner may read it. The users never see it.",
    ],
)
def test_words_and_numbers_that_have_nothing_to_do_with_each_other_hide_nothing(question, typed):
    """Both are everyday things in answers about software, and the longer an answer is, the more
    of them it holds."""
    assert read(question, typed) == typed


def test_only_the_sentence_with_the_login_is_hidden():
    before = "Keep port 8321 for the tools; "
    after = "The export can wait until 2027.\nAnd no new tables please."
    typed = f"{before}log in as acme with horse7battery. {after}"
    assert read("What should I do next?", typed) == f"{before}{HIDDEN} {after}"
    twice = "password: horsebattery\nport 8321\nPIN 4711"
    assert read("What should I do next?", twice) == f"{HIDDEN} port 8321\n{HIDDEN}"


def test_in_an_option_only_a_clear_word_for_a_login_counts():
    """Claude names many things there, so "login" and "tokens" say nothing about the answer."""
    asks = "With a password: type it under Other\nLater: "
    names = "After the login page: The users wait for it\nNow: with fewer tokens"
    assert read("How do I reach the box?", "horse7battery", around=asks) == HIDDEN
    for typed in ("v2.1.0-rc1", "gemma4:31b, as yesterday", "box7-new"):
        assert read("Which one do we ship?", typed, around=names) == typed


def test_one_word_for_a_login_is_enough_to_make_no_note():
    for text in ("the primary key", "5000 tokens", "DB_PASS", "WLAN-Schlüssel", "a login page"):
        assert speaks_of_a_login(text)
    assert not speaks_of_a_login("the spinning monkeys pass the passage at port 8321")


@pytest.mark.parametrize(
    "line",
    ["log in ", "key/", "session 4711 login of acme took 12 ms ", "a1b2c3 ", "what is a ", "\n"],
)
def test_a_long_text_that_somebody_pastes_is_judged_in_a_moment(line):
    """While it is read nothing else happens, and a piece can hold a megabyte."""
    began = time.process_time()
    read("What did the login print?", line * (1_000_000 // len(line)))
    assert time.process_time() - began < 25  # it takes one to five seconds
