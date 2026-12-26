"""kbcore.scrub_rules — the forms in which a credential is written, and what only looks like one.

Every value is invented and put together at run time, shaped like the real thing: the
repository is public, and a secret scanner must not mistake a test for a leak.
"""

from __future__ import annotations

import hashlib
import json
import random
import string
import time
from pathlib import Path

import pytest

from kbcore.scrub import scrub

ALNUM = string.ascii_letters + string.digits
UPPER = string.ascii_uppercase + string.digits
HEX = "0123456789abcdef"


def fake(tag: str, length: int, alphabet: str = ALNUM) -> str:
    """The same ``length`` random-looking characters for a ``tag`` on every run."""
    out, i = "", 0
    while len(out) < length:
        digest = hashlib.sha256(f"{tag}/{i}".encode()).digest()
        out += "".join(alphabet[b % len(alphabet)] for b in digest)
        i += 1
    return out[:length]


PW = fake("a", 18)
AWS = fake("c", 38) + "/+"
API = fake("f", 32, HEX)
GHO = "gh" + "o_" + fake("i", 36)
QUOTED = "can't4get-2024"  # a password that holds a quote
WIREGUARD = fake("V", 42) + "8="

# name -> (text with %s where the secret stands, the secret, the label it must be counted under)
FORMS: dict[str, tuple[str, str, str]] = {
    "a key in JSON": ('{ "password": "%s" }', PW, "credential"),
    "a key in JSON, compact": ('{"user":"app","password":"%s","port":5432}', PW, "credential"),
    "a key in a Python dict": ("{ 'password': '%s' }", PW, "credential"),
    "a password without a digit in JSON": ('{ "password": "%s" }', "Kra!ch&Bum", "credential"),
    "client_secret in JSON": ('{ "client_secret": "%s" }', PW, "credential"),
    "secretAccessKey in JSON": ('{ "secretAccessKey": "%s" }', AWS, "credential"),
    "apiKey in JSON": ('{ "apiKey": "%s" }', API, "credential"),
    "Authorization in JSON": ('{ "Authorization": "Bearer %s" }', API, "auth_header"),
    "AWS in .env": ("AWS_SECRET_ACCESS_KEY=%s", AWS, "credential"),
    "AWS in a credentials file": ("aws_secret_access_key = %s", AWS, "credential"),
    "an API key in .env": ("MAPS_API_KEY=%s", API, "credential"),
    "an API key in .env, quoted": ("MAPS_API_KEY='%s'", API, "credential"),
    "an API key in YAML": ("maps_api_key: %s", API, "credential"),
    "an API key in a header": (
        "curl -H 'X-Api-Key: %s' https://api.example.com",
        API,
        "credential",
    ),
    "an API key in a sentence": ("The API key: %s works for the test box.", API, "credential"),
    "a secret key in .env": ("APP_SECRET_KEY=%s", fake("x", 24), "credential"),
    "a secret key base": ("SECRET_KEY_BASE=%s", fake("r", 64, HEX), "credential"),
    "Wi-Fi": ('#define WIFI_PASS "%s"', "abcdef", "credential"),
    "Arduino secret": ('#define SECRET_PASS "%s"', PW, "credential"),
    "MQTT": ('#define MQTT_PASS\t"%s"', PW, "credential"),
    "station": ('#define STAPSK "%s"', PW, "credential"),
    "Blynk": ('#define BLYNK_AUTH_TOKEN "%s"', PW, "credential"),
    "API key": ('#define API_KEY "%s"', PW, "credential"),
    "device": ('#define DEVICE_SECRET "%s"', PW, "credential"),
    "Wi-Fi pointer": ('static const char *PSK = "%s";', PW, "credential"),
    "char array": ('char pass[] = "%s";', PW, "credential"),
    "char pointer": ('constexpr const char* AUTH = "%s";', PW, "credential"),
    "Arduino String": ('static String WIFI_PASSWORD = "%s";', "a b cd", "credential"),
    "password with spaces": ('DB_PASSWORD="%s"', "Xk4 mP9qLw2zz 99", "credential"),
    "a word list": ('password: "%s"', "correct horse 9 battery", "credential"),
    "a word list in JSON": ('{"password": "%s"}', "correct horse battery staple", "credential"),
    "password in JSON": ('{"password": "%s", "port": 12}', "Sommer 2024 Garten!", "credential"),
    "passwd": ('passwd: "%s", user="keep"', r"abc \"def\" 42", "credential"),
    "passphrase with spaces": ('passphrase: "%s"', "blue horse 42 battery", "credential"),
    "sshpass with spaces": ("sshpass -p '%s' ssh acme", "blue horse 42", "credential"),
    "SMTP_PASS in .env": ("SMTP_PASS=%s", PW, "credential"),
    "DB_PWD in .env": ("DB_PWD='%s'", PW, "credential"),
    "another key in .env": ("APP_KEY=%s", "base64:" + fake("k", 43) + "=", "credential"),
    "RAILS_MASTER_KEY": ("RAILS_MASTER_KEY=%s", API, "credential"),
    "a key as an index": ('os.environ["KB_TOKEN"] = "%s"', PW, "credential"),
    "a bytes literal": ('password = b"%s"', PW, "credential"),
    "a value inside a call": ('token = SecretStr("%s")', PW, "credential"),
    "code quoted in Markdown": ("Set `DB_PASSWORD=%s` first.", PW, "credential"),
    "--token X": ("tool login --token %s", API, "credential"),
    "--db-password X": ('tool login --db-password "%s"', PW, "credential"),
    "GitHub gho_": ("%s", GHO, "github_token"),
    "GitHub ghs_": ("%s", "gh" + "s_" + fake("s", 36), "github_token"),
    "GitHub fine-grained": ("%s", "github" + "_pat_" + fake("j", 70), "github_token"),
    "GitLab": ("%s", "gl" + "pat-" + fake("l", 20), "gitlab_token"),
    "Slack": ("%s", "xo" + "xb-" + fake("m", 12, "123456789") + "-" + fake("n", 24), "slack_token"),
    "Teams webhook": (
        "https://acme.webhook.office.com/webhookb2/%s",
        f"{fake('j', 36)}@{fake('a', 36)}/IncomingWebhook/{API}/{fake('b', 36)}",
        "webhook",
    ),
    "Hugging Face": ("%s", "hf_" + fake("h", 34), "huggingface_token"),
    "npm": ("%s", "npm_" + fake("n", 36), "npm_token"),
    "PyPI": ("%s", "pypi-" + fake("p", 60), "pypi_token"),
    "Tailscale": ("%s", "tskey-auth-" + fake("a", 40), "tailscale_token"),
    "Stripe test": ("%s", "sk_test_" + fake("k", 24), "stripe_key"),
    "Stripe webhook": ("%s", "whsec_" + fake("w", 32), "stripe_key"),
    "Slack app": ("%s", "xapp-1-" + fake("a", 40), "slack_token"),
    "DigitalOcean": ("%s", "dop_v1_" + fake("d", 64, HEX), "digitalocean_token"),
    "SendGrid": ("%s", "SG." + fake("s", 22) + "." + fake("t", 43), "sendgrid_token"),
    "AWS temporary": ("%s", "ASIA" + fake("a", 16, UPPER), "aws_key"),
    "Slack webhook": (
        "https://hooks.slack.com/services/%s",
        f"T{fake('T', 9, UPPER)}/B{fake('B', 10, UPPER)}/{fake('w', 24)}",
        "webhook",
    ),
    "Discord webhook": (
        "https://discord.com/api/webhooks/%s",
        f"{fake('D', 18, '123456789')}/{fake('q', 68)}",
        "webhook",
    ),
    "Slack webhook, the slashes escaped": (
        r"url:https:\/\/hooks.slack.com\/services\/%s",
        rf"T{fake('T', 9, UPPER)}\/B{fake('B', 10, UPPER)}\/{fake('w', 24)}",
        "webhook",
    ),
    "Slack webhook in another address": (
        "https://a.example.com/r?to=https%%3A%%2F%%2Fhooks.slack.com%%2Fservices%%2F%s&x=1",
        f"T{fake('T', 9, UPPER)}%2FB{fake('B', 10, UPPER)}%2F{fake('w', 24)}",
        "webhook",
    ),
    "Discord webhook, the slashes escaped": (
        r"url:https:\/\/discord.com\/api\/v10\/webhooks\/%s",
        rf"{fake('D', 18, '123456789')}\/{fake('q', 68)}",
        "webhook",
    ),
    "Discord webhook in another address": (
        "https://a.example.com/r?to=https%%3A%%2F%%2Fdiscord.com%%2Fapi%%2Fwebhooks%%2F%s&x=1",
        f"{fake('D', 18, '123456789')}%2F{fake('q', 68)}",
        "webhook",
    ),
    "Telegram bot": ("bot number 987654321%s", ":AA" + fake("t", 33), "telegram_token"),
    "Telegram bot in an address": (
        "https://api.telegram.org/bot987654321%s/getMe",
        "%3AAA" + fake("t", 33),
        "telegram_token",
    ),
    "Telegram bot in .env": (
        "TELEGRAM_BOT_TOKEN=987654321%s",
        ":AA" + fake("t", 33),
        "telegram_token",
    ),
    "Stripe": ("%s", "sk" + "_live_" + fake("d", 24), "stripe_key"),
    "Stripe, restricted": ("%s", "rk" + "_live_" + fake("d", 24), "stripe_key"),
    "Google API key": ("%s", "AI" + "za" + fake("e", 35), "google_api_key"),
    "a URL without a user name": ("redis://:%s@cache:6379/0", PW, "url_credentials"),
    "curl -u, quoted": ('curl -u "admin:%s" https://x.example.com', PW, "basic_auth"),
    # The forms that were known before must stay known.
    "password=X": ("password=%s", PW, "credential"),
    "password: X": ("password: %s", PW, "credential"),
    'password: "X"': ('password: "%s"', PW, "credential"),
    "a header": ('curl -H "Authorization: Bearer %s"', API, "auth_header"),
    "curl -u": ("curl -u admin:%s https://x.example.com", PW, "basic_auth"),
    "a URL with a user name": ("postgres://app:%s@db/app", PW, "url_credentials"),
    "a URL as PHP writes it in JSON": (r"url:postgres:\/\/app:%s@db\/app", PW, "url_credentials"),
    "and without a user name": (r"url:redis:\/\/:%s@cache:6379\/0", PW, "url_credentials"),
    "TOKEN=gho_": ("GH_TOKEN=%s", GHO, "github_token"),
    "OpenAI, Anthropic": ("%s", "s" + "k-ant-api03-" + fake("u", 60), "api_key"),
    "ntfy": ("%s", "t" + "k_" + fake("v", 29), "ntfy_token"),
    "our own token": ("%s", "kb" + "g_" + fake("w", 43), "kb_token"),
    "our own enrolment code": ("%s", "kb" + "e_" + fake("y", 43), "kb_enrol_code"),
    "GitHub ghp_": ("%s", "gh" + "p_" + fake("z", 36), "github_token"),
    "AWS key id": ("%s", "AK" + "IA" + fake("A", 16, UPPER), "aws_key"),
    "Google client secret": ("%s", "GOC" + "SPX-" + fake("B", 28), "google_secret"),
    "Google access token": ("%s", "ya" + "29." + fake("C", 60), "google_access_token"),
    "Google refresh token": ("%s", "1/" + "/0" + fake("D", 60), "google_refresh_token"),
    "age identity": ("%s", "AGE-SECRET" + "-KEY-1" + fake("E", 58, UPPER), "age_identity"),
    "JWT": ("%s", ".".join("ey" + "J" + fake(f"F{i}", 30) for i in range(3)), "jwt"),
    # A blank that is no space: a table of a web page is copied with tabs and no-break spaces.
    "a tab behind the colon": ("Password:\t%s", PW, "credential"),
    "a no-break space": ("Password:\u00a0%s", PW, "credential"),
    "a tab behind --token": ("tool login --token\t%s", API, "credential"),
    "a tab behind -u": ("curl -u\tadmin:%s https://x.example.com", PW, "basic_auth"),
    "a tab in a header": ("Authorization:\tBearer\t%s", API, "auth_header"),
    "a coloured value": ("password: \x1b[32m%s\x1b[0m", PW, "credential"),
    "coloured by jq": ('"password"\x1b[0m: \x1b[0;32m"%s"\x1b[0m,', PW, "credential"),
    # A value ends at its own quote, and not at any other.
    "an apostrophe in double quotes": ('DB_PASSWORD="%s"', QUOTED, "credential"),
    "an apostrophe in JSON": ('{"password": "%s"}', QUOTED, "credential"),
    "an apostrophe in YAML": ("password: %s", QUOTED, "credential"),
    "two apostrophes": ('password: "%s"', "Rock'n'Roll-2024", "credential"),
    "a double quote in single ones": ("DB_PASSWORD='%s'", 'a"b9!kLmN0pQ', "credential"),
    "a backslash in quotes": ("PGPASSWORD='%s' psql", "p\\4ss-word-2024", "credential"),
    "an apostrophe behind -u": ('curl -u "me:%s" https://a.b', QUOTED, "basic_auth"),
    "a backtick in a URL": ("postgres://app:%s@db/app", "it`s4ever-2024", "url_credentials"),
    "an apostrophe behind --password": ('x login --password "%s"', QUOTED, "credential"),
    # Other ways to write "is", and a user in a Windows domain.
    "a comparison": ('if (password=="%s")', PW, "credential"),
    "an arrow": (':password=>"%s"', PW, "credential"),
    "a declaration in Go": ('password := "%s"', PW, "credential"),
    "-u with a domain": ("curl --ntlm -u ACME\\bob:%s https://a.b", PW, "basic_auth"),
    "a URL with a domain": ("smb://ACME\\bob:%s@files.example.com/x", PW, "url_credentials"),
    "-u at the start": ("-u admin:%s \\", PW, "basic_auth"),
    "--token at the start": ("--token %s \\", API, "credential"),
    # On a line below the label, as a hosting mail or a web page shows a login.
    "on the next line": ("Password:\n%s\n", PW, "credential"),
    "below an empty line": ("API token:\n\n%s\n", API, "credential"),
    "below Windows line breaks": ("Password:\r\n\r\n%s\r\n", PW, "credential"),
    "below a setting without a value": ("PASSWORD=\n%s\n", PW, "credential"),
    "below, indented and in quotes": ('token:\n    "%s",\n', PW, "credential"),
    "below, in backticks": ("Secret:\n\n`%s`\n", QUOTED, "credential"),
    "below, in base64": ("Token:\n%s\n", fake("t", 43) + "=", "credential"),
    "below, short and simple": ("Password:\n%s\n", "hunter2", "credential"),
    "below a bold label": ("**Password:**\n%s\n", PW, "credential"),
    "below, in a numbered listing": ("     8→Password:\n     9→%s\n", PW, "credential"),
    "below, bold and in backticks": ("Password:\n**`%s`** and more", PW, "credential"),
    "below, before a full stop": ("Password:\n`%s`.\n", PW, "credential"),
    # In a block of code, as Claude hands a login over.
    "below, in a block": ("Password:\n\n```\n%s\n```\n", PW, "credential"),
    "below, in a block with a language": ("**Token:**\r\n```text\r\n%s\r\n```", API, "credential"),
    "below, in a numbered block": ("     8→Secret:\n     9→```\n    10→%s\n", PW, "credential"),
    "below, a block in a patch": ('{"lines":["+Token:","+```","+%s","+```"]}', API, "credential"),
    # The patch that an edit leaves in a transcript has the same lines, each a string with a sign.
    "below, in a patch": ('{"lines":["+Password:","+%s","+User: bob"]}', PW, "credential"),
    "below, indented in a patch": ('{"lines":["   api_key:","     \'%s\'"]}', PW, "credential"),
    "below an empty line, in a patch": ('{"lines":["+Token:","+","+%s"]}', API, "credential"),
    # Markdown, as Claude writes a login down.
    "a bold label": ("**Password:** %s\n", PW, "credential"),
    "a bold label, the colon outside": ("* **DB password**: %s\n", PW, "credential"),
    "a bold label and backticks": ("- **Token:** `%s` (change it)", PW, "credential"),
    "a bold name of a setting": ("**`KB_TOKEN`**: `%s`", PW, "credential"),
    "a bold label, before a full stop": ("**Password:** `%s`.", PW, "credential"),
    "a bold label without a blank": ("**Password:**`%s`", PW, "credential"),
    "a bold line": ("**Password: `%s`**", PW, "credential"),
    "bold and in backticks": ("Password: **`%s`**", PW, "credential"),
    "in three backticks": ("Password: ```%s```", QUOTED, "credential"),
    "in three quotes": ('password = """%s"""', PW, "credential"),
    "a row of a table": ("| Password | %s |", PW, "credential"),
    "a row of a table, marked up": ("| **Admin password** | `%s` | once |", PW, "credential"),
    "a token in a table": ("|API token|%s|", API, "credential"),
    "a label with a colon in a table": ("| **Password:** | `%s` |", PW, "credential"),
    # Other labels, and the places in SQL and in commands that need none.
    "a label that says whose": ("Password (root): %s\n", PW, "credential"),
    "a label that says for whom": ("the password for bob@db01: %s\n", PW, "credential"),
    "a label with more words": ("Password for the admin user: %s\n", PW, "credential"),
    "whose, in a table": ("| Password (root) | %s |", PW, "credential"),
    "pass in YAML": ("smtp:\n  user: bob\n  pass: %s\n", PW, "credential"),
    "pass in JSON": ('{"user":"bob","pass":"%s"}', PW, "credential"),
    "pass, bold": ("- **Pass:** `%s`\n", PW, "credential"),
    "Pwd in a connection string": ("Server=db;Uid=sa;Pwd=%s;Encrypt=yes", PW, "credential"),
    "a passphrase": ("Backup passphrase: %s\n", PW, "credential"),
    "an element of XML": ("<server><password>%s</password></server>", PW, "credential"),
    "one with a prefix": ("<db:adminPassword>%s</db:adminPassword>", PW, "credential"),
    "PASSWORD in SQL": ("ALTER USER app WITH PASSWORD '%s';", PW, "credential"),
    "IDENTIFIED BY in SQL": ("CREATE USER app IDENTIFIED BY '%s';", PW, "credential"),
    "identified by in SQL": ("alter user app identified by '%s';", PW, "credential"),
    "IDENTIFIED WITH in SQL": ("IDENTIFIED WITH 'sha2_password' BY '%s'", PW, "credential"),
    "mysql -p": ('mysqldump -h db01 -u "root" -p%s shop > x', PW, "credential"),
    "mariadb -p": ("mariadb -uroot -p'%s' shop", PW, "credential"),
    "sshpass -p": ("sshpass -p '%s' ssh bob@db01", PW, "credential"),
    "docker login -p": ("docker login -u bob -p %s r.example.com", PW, "credential"),
    "docker login -p=": ("docker login -p=%s r.example.com", PW, "credential"),
    ".netrc": ("machine db01\n  login bob\n  password %s\n", PW, "credential"),
    # Keys that are known by their length behind the label.
    "a WireGuard key": ("[Interface]\nPrivateKey = %s\n", WIREGUARD, "credential"),
    "a WireGuard key between peers": ("PresharedKey=%s\n", WIREGUARD, "credential"),
    "a WireGuard key in a command": ("wg genkey; private-key %s\n", WIREGUARD, "credential"),
    "the key of a wallet": ('PRIVATE_KEY="%s"', "0x" + fake("W", 64, HEX), "credential"),
    "the key of a wallet in JSON": ('{"privateKey":"%s"}', "0x" + fake("W", 64, HEX), "credential"),
    # No label says what this is, but the name of the file does (tests/test_scrub_selection.py).
    "marked in a file of logins": (
        "<ide_selection>The user selected the lines 1 to 1 from /home/me/box-login.txt:\n%s\n\n"
        "This may or may not be related to the current task.</ide_selection>",
        "bob hunter2",
        "selection",
    ),
}
# What can stand directly before it. In a row the first five end in a letter.
LEADS = {
    "a line break": "\n",
    "a Windows line break": "\r\n",
    "a tab": "\t",
    "a colour": "\x1b[1;32m",
    "the end of a colour": "\x1b[m",
    "a line number": "\n     1→",
}


def _row(text: str) -> str:
    """One line of a transcript as the client writes it: compact, quotes escaped."""
    record = {"type": "user", "message": {"role": "user", "content": f"before\n{text}\nafter it"}}
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False)


def _is_in(secret: str, text: str) -> bool:
    """Also as a JSON text writes it, and a JSON text in a JSON text."""
    once = json.dumps(secret)[1:-1]
    return any(form in text for form in (secret, once, json.dumps(once)[1:-1]))


@pytest.mark.parametrize("name", FORMS)
def test_every_form_is_removed_and_counted_once(name):
    template, secret, label = FORMS[name]
    text = f"before {template % secret} after"
    clean, found = scrub(text)
    assert secret not in clean
    assert found == {label: 1}
    if " " in secret:
        assert clean == text.replace(secret, f"[REDACTED:{label}]")
    before, after = template.split("%s")
    assert clean.startswith("before") and clean.endswith(f"{after} after"), clean
    assert scrub(clean) == (clean, {}), "a second pass must find nothing, or counts would lie"


@pytest.mark.parametrize("name", FORMS)
def test_every_form_is_removed_from_a_transcript_line_that_still_parses(name):
    template, secret, label = FORMS[name]
    clean, found = scrub(_row(template % secret))
    assert json.dumps(secret)[1:-1] not in clean
    assert found == {label: 1}
    content = json.loads(clean)["message"]["content"]
    assert content == scrub(f"before\n{template % secret}\nafter it")[0], "same result as in text"


@pytest.mark.parametrize("lead", LEADS.values(), ids=LEADS)
@pytest.mark.parametrize("name", FORMS)
def test_what_stands_before_a_secret_does_not_hide_it(name, lead):
    """In a row a line break is `\\n` and a colour code ends in `m`. A rule that looks for the
    start of a word took that letter for one, and a key on a line of its own was stored."""
    template, secret, label = FORMS[name]
    text = f"cat it{lead}{template % secret}\nbye"
    for form in (text, _row(text), json.dumps({"out": text}), _row(json.dumps({"out": text}))):
        clean, found = scrub(form)
        assert not _is_in(secret, clean) and found == {label: 1}, form


def test_a_row_and_its_text_are_scrubbed_alike():
    """A rule that misreads an escape finds less in a transcript line than in the text that it
    holds, or eats a part of the line. Random values of every sign, in every kind of quotes."""
    rng = random.Random(20261223)
    names = ["password", "DB_PASSWORD", '"password"', "'token'", "api_key", "SMTP_PASS", "--token"]
    names += ["-u admin", "https://u", "Authorization", "the secret", "sk-", "tk_", "word"]
    names += ["**Password:**", "**Token**", "Password (a)", "pass", "Passphrase", "mysql -p"]
    signs = "=|: |:| = |:\t| |\t|=>|==|:\u00a0|: Bearer |\n|: \x1b[32m|:\n|:\r\n\r\n  ".split("|")
    signs += [":\n```\n", ":\n\n```sh\n"]
    between = " |\n|\t||\\|, | don't |C:\\new|@h/x |}|\"|\x1b[0m|\x07".split("|")
    changed = 0
    for _ in range(4000):
        text = ""
        for _ in range(rng.randint(1, 4)):
            quote = rng.choice(["", "", "", '"', "'", "`", "**`", "```", '"""', "'``"])
            letters = rng.choice([ALNUM, ALNUM + string.punctuation])
            value = "".join(rng.choices(letters, k=rng.choice([5, 8, 12, 24, 40])))
            text += rng.choice(names) + rng.choice(signs) + quote + value + quote[::-1]
            text += rng.choice(between)
        clean, _ = scrub(text)
        assert scrub(clean) == (clean, {}), text
        row, _ = scrub(json.dumps({"c": text}, separators=(",", ":"), ensure_ascii=False))
        assert json.loads(row)["c"] == clean, text
        changed += clean != text
    assert changed > 1500, "the premise: most of these hold something"


def test_the_letters_of_an_escaped_character_do_not_hide_a_key():
    template, key, label = FORMS["OpenAI, Anthropic"]
    for text in (json.dumps(f"ü{key}"), f"https://a.b/?q%3d{key}"):
        assert scrub(text)[1] == {label: 1} and key not in scrub(text)[0], text


@pytest.mark.parametrize("password", ["$ecret1", "{abc", "<abc", "$ecret-x"])
def test_a_url_password_that_starts_like_code_is_still_removed(password):
    clean, found = scrub(f"postgres://app:{password}@db/app")
    assert clean == "postgres://[REDACTED:url_credentials]@db/app" and sum(found.values()) == 1


def test_what_says_where_the_secret_stood_stays():
    clean, _ = scrub(f'KB_DB_PASSWORD={PW} and {{"token": "{API}"}} and curl -u me:{PW} x')
    assert clean == (
        'KB_DB_PASSWORD=[REDACTED:credential] and {"token": "[REDACTED:credential]"} '
        "and curl -u [REDACTED:basic_auth] x"
    )


def test_a_value_below_its_label_is_found_where_the_text_ends():
    texts = [f"Password:\n{PW}", f"He wrote 'Password:\n{PW}'", f"Password: \n{PW}  "]
    texts += [f"Password:\n`{PW}`.", f"Password:\n**`{PW}`**.", f"Password:\n```\n{PW}\n```"]
    for text in texts:
        clean = scrub(text)[0]
        assert clean == text.replace(PW, "[REDACTED:credential]")
        assert json.loads(scrub(json.dumps({"text": text}))[0]) == {"text": clean}


@pytest.mark.parametrize("sign", ["-", "+", " "])
def test_the_patch_of_an_edit_loses_the_password_and_nothing_else(sign):
    """A session that takes a login out of a file has it in its transcript once more, as lines of
    the patch. There the quote that closes the label was read as one that opens a value."""
    lines = [" # Router", f"{sign}Password:", f"{sign}{PW}", "+see the vault"]
    clean, found = scrub(json.dumps({"lines": lines}, separators=(",", ":")))
    assert found == {"credential": 1}
    assert json.loads(clean)["lines"] == [*lines[:2], f"{sign}[REDACTED:credential]", lines[3]]


def test_an_env_listing_loses_every_secret_whatever_comes_first():
    """The old rule ran on over the line breaks of a transcript line, so a password in the first
    line hid all that followed. Each value has to be found on its own now."""
    listing = "\n".join(
        [
            "NODE_ENV=production",
            f"DB_PASSWORD={PW}",
            f"AWS_SECRET_ACCESS_KEY={AWS}",
            f"MAPS_API_KEY={API}",
            f"APP_SECRET_KEY={fake('x', 24)}",
            f"SMTP_PASS={fake('s', 14)}",
            f"REDIS_URL=redis://:{fake('h', 24)}@cache:6379/0",
            "LOG_LEVEL=info",
        ]
    )
    secrets = (PW, AWS, API, fake("x", 24), fake("s", 14), fake("h", 24))
    for lines in (listing.split("\n"), [*reversed(listing.split("\n"))]):
        numbered = "\n".join(f"{i:6d}→{line}" for i, line in enumerate(lines, 1))
        for text in ("\n".join(lines), numbered):
            for form in (text, _row(text)):
                clean, found = scrub(form)
                assert [s for s in secrets if s in clean] == []
                assert found == {"credential": 5, "url_credentials": 1}
                assert "NODE_ENV=production" in clean and "LOG_LEVEL=info" in clean
            json.loads(scrub(_row(text))[0])


# --- the value ends where the value ends ----------------------------------------


@pytest.mark.parametrize(
    "ending",
    [
        f"set password={PW}",
        "I need the deploy token:",
        "class Login {\n  password: string;",
        "sort -u",
        f"curl -u admin:{PW}",
        "see https://example.com",
    ],
)
def test_a_message_that_ends_like_a_setting_is_not_lost(ending):
    """The old rules ran on to the next blank. Compact JSON has none after a message, so they
    ate the closing quote, the line no longer parsed and the drain dropped the message."""
    record = {"message": {"role": "assistant", "content": f"All done. {ending}"}, "by": "me@acme"}
    clean, _ = scrub(json.dumps(record, separators=(",", ":")))
    assert json.loads(clean)["message"]["content"].startswith("All done. ")
    assert json.loads(clean)["by"] == "me@acme"


def test_a_code_fence_after_the_word_token_survives():
    text = "Create a token:\n\n```bash\nkb setup\n```\n\n## Next\n\npassword:\n  - one\n"
    assert scrub(text) == (text, {})


def test_the_documents_of_this_repository_keep_their_shape():
    """They are scanned into the KB every day. One eaten fence put half of README.md into a
    code block, and its headings were lost to search."""
    root = Path(__file__).resolve().parents[1]
    for path in (*root.glob("*.md"), *root.glob("docs/*.md")):
        text = path.read_text(encoding="utf-8")
        clean, _found = scrub(text)
        shape = [line for line in text.splitlines() if line.startswith(("#", "```", "|"))]
        assert [line for line in clean.splitlines() if line.startswith(("#", "```", "|"))] == shape


# --- what is no secret ------------------------------------------------------------

LEFT_ALONE = [
    # code
    'It needs a new token: kb_setup(project="acme") in a session.',
    "connect(password=getpass())",
    '#define WIFI_SSID "example42"',
    '#define PUBLIC_KEY "example42"',
    '#define PASS_COUNT "example42"',
    '#define PSK "short"',
    '#define SECRET_PASS "your-password"',
    'String password = "changeme";',
    'char auth[] = "<your token>";',
    'String password = "<password goes here>";',
    'char pass[] = "xxxx";',
    'char *token = "";',
    "https://acme.webhook.office.com/home",
    "npm_config_registry hf_model pypi-package",
    "token = mint_token()",
    "token = principals.create_principal(",
    'token = payload.get("access_token")',
    "secret = principals.rotate(name)",
    "TOKEN = Path(__file__).resolve().parents[2]",
    "return Credential(token=issued.token, secret=str(secret), is_owner=False)",
    "password = settings.kb_db_password",
    '"client_secret": settings.google_client_secret,',
    'return {"access_token": access_token, "refresh_token": refresh_token}',
    'client.post("/login", data={"token": TEST_TOKEN}, follow_redirects=False)',
    "aws_secret_access_key=aws_secret_access_key,",
    "api_key = request.query_params.get(self.model.name)",
    "secret_key = self.secret_keys[-1]",
    'api_key = os.environ["S3_API_KEY"]',
    "const { accessToken } = await login({ password: newPassword });",
    "interface Login { password: string; token?: string | null }",
    "def login(password: str, token: Token | None = None) -> None:",
    "token: Optional[str] = None",
    'tokenizer(eos_token="<|im_end|>", mask_token="[MASK]")',
    '{"token": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "colour_token": "#1a2b3c"}',
    "verify_token=False, password=None)",
    'token = f.encrypt(b"A really secret message.")',
    'url += "?token=\'"+token+"\'"',
    "html += '<a data-token=\"'+token+'\">'",
    "re.compile(r'password=\"([\\w-]+)\"')",
    "if token == previous_token or password == '':",
    # shell, compose and templates
    'KB_TOKEN="$PROJ_TOKEN"',
    'TOKEN="${KB_TOKEN:-${KB_ENROL_CODE:-}}"',
    'KB_TOKEN=$(grep -m1 token "$CFG")',
    "grep '^DB_PASSWORD=' $A/.env > $B/.env; grep '^DB_HOST=' $A/.env >> $B/.env",
    "POSTGRES_PASSWORD: ${KB_DB_PASSWORD}",
    'curl -u "$NTFY_USER:$NTFY_PASSWORD" https://ntfy.example.com',
    "git clone https://x-access-token:${GITHUB_TOKEN}@github.com/acme/app",
    "token: ${{ secrets.GITHUB_TOKEN }}",
    'f"KB_TOKEN={token_line}"',
    "date -u +%Y-%m-%dT%H:%M:%SZ",
    "psql postgres://app:$PGPASSWORD@db/app",
    "f'postgres://app:{password}@db/app' or postgres://app:<password>@db/app",
    "docker build --secret id=npmrc2,src=$HOME/.npmrc .",
    "docker run -u 1000:1000 acme/app",
    "docker run -u app\nlisten:127.0.0.1:8080",
    "echo $PASS | docker login --username acme --password-stdin",
    "CACHE_KEY=deps-v2-linux-x64-20261201",
    "VAPID_PUBLIC_KEY=BEl62iUYgUivxIkv69yViEuiBIa40HI",
    "SESSION_LOCK_KEY = 0x6B62746573744142",
    f"PublicKey = {WIREGUARD}",
    "PrivateKey = /etc/wireguard/wg0.key",
    f"private key fingerprint {fake('Y', 64, HEX)}",
    'SORT_KEY = settings.sort_key_v2 or "created_at"',
    "OLD_PWD=/home/dev/shop2026/app",
    "kb principal create ci-reporter --token --expires 2026-12-31",
    # prose and documentation
    "Use --token instead of the environment, and --password interactively.",
    "The --password argument was removed in version 2.",
    "Create one here, then paste the token: https://github.com/settings/tokens",
    "password: /run/secrets/db_password",
    "secret=~/.config/acme/secret.key",
    "password: ********",
    "token: <your-token>",
    '"password": "Enter your password"',
    '"password": "Passwort*", "token": "Zugangscode?"',
    '"token": "string", "secret": "client_secret", "api_key": "Your API key"',
    '"token_uri": "https://oauth2.googleapis.com/token"',
    '{"say":"it holds KB_TOKEN=\\"\\"","session2026":"b"}',  # three quotes, but not of one value
    'connect(user="bob", password="",database="shop2026")',
    '"input_token":1234567890123456,"output":12',
    "The access key: ask the owner. The secret key is not in the vault.",
    "The password: isn't it on the note? The token: doesn't expire.",
    "task-scheduling-service-v2 and disk-encryption-at-rest-2026 are branches",
    "gtk_container_add() and gtk_application_new() return void",
    "Authorization: Bearer <token>",
    '{"url":"https://example.com","author":"me@example.com"}',
    "see https://example.com\nowner:me@example.com",  # the line break is no domain
    # the line below a label
    "Password:\nrequired",
    "Enter the password:\nforgotten",
    "Password:\n\n\n\nstep-2",
    "Send me the password:\nversion2 is what we use",
    "Password:\nbob@db01:~$ ls -l",
    "Password:\n********",
    "Valid token:\n2026-12-24",
    "Create a token:\nhttps://example.com/settings/tokens?type=beta2",
    "Create a token:\n[step2](https://example.com/settings/tokens?type=beta2)",
    "Create a token:\n===============",
    "KB_TOKEN=\nKB_PORT=8080\nKB_S3_ID=\nKB_DIR=/srv/kb2",
    "KB_TOKEN=\nKB_S3_ID=",
    "     3→KB_TOKEN=\n     4→KB_PORT=8080",
    "secret:\n  acme-tls-2026:\n    optional: true",
    "password:\n  ${DB_PASSWORD2}",
    "if token:\n    self.count+=1",
    "Create a token:\n```sh\n./setup2.sh --print\n```",
    "```yaml\npassword:\n```\n\n## Step 2\n",
    '{"label":"Password:\\n","id2222222":5}',
    '["Password:\\n","id2222222","b"]',
    '{"lines":["-password:","-user2name: bob","+KB_TOKEN=","+KB_S3_ID=9"]}',
    '{"lines":["+Password:","+********","-Token:","-${KB_TOKEN_2}"," secret:"," - db2"]}',
    # Markdown about passwords
    "- **Token:** RS256-signed, valid for 15 minutes",
    "**Token**: uint32_t",
    "- **Password:** argon2id",
    "**Token:** 2026-12-24",
    "**Password:** unchanged",
    "**Password:** `${DB_PASSWORD_2}`",
    "| Token | 15 minutes | 2026-12-24 |",
    "| Fix the token | f344e57abc | done |",
    f"| Fix the token | {'3f2a9c1e' * 5} | done |",
    "| Session token | 01234567-89ab-4cde-8f01-23456789abcd |",
    "| Secret | acme-tls-2026 | k8s/acme-tls-2026/db |",
    "| Token | Team2Alpha and Team3Beta |",
    "| Token | Nov2026 |",
    "| Password | StringField | not null |",
    "| `password` | `String(128)` | not null |",
    "if(e.username||e.password||e.apiKey2Value||null)",
    "if (pass==round2of34) stop",
    "re.compile(r'(password|passwd|secret|token|api_key2)')",
    # the same words with another meaning
    "First pass: qwen3-14b, second pass: gemma3-12b",
    "PASS: test-ipv6-12a",
    "pass: attempt-2-failed",
    "pass: OAuth2-Login",
    "pass: $SMTP2_PASS2",
    "pass: config.smtp.pass2024",
    "pass: 'Ab12cd3'",
    "PWD=/home/dev/shop2026/app",
    "PWD=~/Shop2026/App22",
    "pwd: './shop2026/app22'",
    "const pass = config.smtp.pass2024",
    "{pass:182,break:186,continue:190}",
    "password (str): base64-encoded",
    "[sudo] password for bob: 3a7bd3e2360a3d29eea436fcfb7e44c7",
    "<password>your-password</password><password>${env.DB_PW_2}</password>",
    "from <password>step-2 on to the end",
    'log("wrong password "+user2name+" on "+host)',
    "cur.execute('ALTER USER app PASSWORD %s', (new2pw,))",
    "GRANT ALL ON shop.* TO app IDENTIFIED BY '<password-2>'",
    "a row is identified by user_id_2, and a view IDENTIFIED BY view_id_2",
    "mysql -u root -p shop_2026 < dump.sql",
    "mysql -u root -p&lt;dump_2026.sql",
    'mysqldump -uroot -p"$MYSQL_PASSWORD" shop2026',
    "docker run --name login -p 127.0.0.1:8080:80 acme/app",
    "docker login -u bob --password-stdin registry2.example.com",
    "the login and password fields of step2",
]


@pytest.mark.parametrize("line", LEFT_ALONE)
def test_code_and_prose_about_secrets_is_left_alone(line):
    assert scrub(line) == (line, {})
    assert scrub(_row(line)) == (_row(line), {})


@pytest.mark.parametrize(
    "value",
    [
        "abc(def)123",  # brackets, but no call
        "Xk3(9fLm2",
        "$ecret-2026!",  # a dollar, but no variable
        "$ecret1",
        "MySecretPassword",  # the word, but no name of a setting
        "string-of-pearls",
        "token_" + fake("t", 24),
        "/" + fake("p", 30),
        "{" + fake("b", 12),
    ],
)
def test_a_password_that_starts_like_code_is_still_removed(value):
    clean, found = scrub(f"DB_PASSWORD={value}\n")
    assert value not in clean and found == {"credential": 1}, clean


# --- private keys -------------------------------------------------------------------

BEGIN, END = "-----BEGIN OPENSSH PRIVATE KEY-----", "-----END OPENSSH PRIVATE KEY-----"
BODY = "\n".join(fake(f"key{i}", 70, ALNUM + "+/") for i in range(5))


def test_a_private_key_is_removed_also_when_its_end_is_missing():
    whole = f"cat id_ed25519\n{BEGIN}\n{BODY}\nabc=\n{END}\nbye"
    assert scrub(whole) == ("cat id_ed25519\n[REDACTED:private_key]\nbye", {"private_key": 1})
    cut = f"head -4 id_ed25519\n{BEGIN}\n{BODY}\nbye now"
    numbered = "\n".join(f"{i:6d}→{line}" for i, line in enumerate(cut.split("\n"), 1))
    for text in (cut, numbered, _row(cut), _row(numbered)):
        clean, found = scrub(text)
        assert found == {"private_key": 1}
        assert not any(line in clean for line in BODY.split("\n")) and "bye now" in clean


def test_texts_that_only_mention_a_key_do_not_lose_what_lies_between():
    rows = "\n".join([_row(f"look for {BEGIN}"), _row("the important message"), _row(END)])
    one = json.dumps({"say": [f"look for {BEGIN}"], "then": "important", "or": END})
    flat = json.dumps({"from": BEGIN, "then": "important", "to": END})
    assert scrub(rows) == (rows, {}) and scrub(one) == (one, {}) and scrub(flat) == (flat, {})


@pytest.mark.parametrize("sign", ["", " ", "+", "-", "-        ", "+        "])
@pytest.mark.parametrize(
    "head", [[], ["Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-128-CBC,{API}", ""]]
)
def test_a_private_key_as_a_list_of_its_lines_is_removed(sign, head):
    """So the client writes the patch of an edited file into its transcript. The case that counts
    is a session that finds a key in a file and takes it out: every line starts with a minus."""
    key = [f"{sign}{line}" for line in [BEGIN, *head, *BODY.split("\n"), "abc=", END]]
    for spaces in (dict(separators=(",", ":")), {}, dict(indent=2)):
        whole = json.dumps({"lines": [" a = 1", *key, "+b = 2"]}, **spaces)
        clean, found = scrub(whole)
        assert found == {"private_key": 1}
        assert json.loads(clean)["lines"] == [" a = 1", f"{sign}[REDACTED:private_key]", "+b = 2"]
        cut = json.dumps({"lines": [" a = 1", *key[:-3]]}, **spaces)  # only the first lines of it
        clean, found = scrub(cut)
        assert found == {"private_key": 1} and len(json.loads(clean)["lines"]) == 2


# --- markers --------------------------------------------------------------------------


def test_a_text_that_was_masked_on_reading_is_stored_with_the_ordinary_marker():
    """kbcore.read_mask shows [HIDDEN:…] for what the database still holds. The copy that a
    session sends back holds nothing any more, so it must not say so."""
    shown = 'KB_TOKEN=[HIDDEN:credential] and "password": "[HIDDEN:credential]"'
    stored = shown.replace("HIDDEN", "REDACTED")
    assert scrub(shown) == (stored, {})
    assert scrub(_row(shown)) == (_row(stored), {})
    about_it = "What is still stored is shown as `[HIDDEN:label]`."
    assert scrub(about_it) == (about_it, {}), "the documents name the marker"


# --- speed ------------------------------------------------------------------------------

SLOW = [
    '#define WIFI_PASS "',
    'char *auth = "a a ',
    'String PSK = "x',
    r"passwd: \"a ",
    "sshpass -p 'a ",
    'token=kb_setup(project="',
    "webhook.office.com/webhookb2/",
    "hf_x npm_x pypi-x tskey-x sk_test_x whsec_x xapp-x dop_v1_x SG.x.x ASIA1 ",
    "token",
    'password: "',
    "api_key=a.",
    "token=a(b ",
    "token=" + "a_" * 30 + "x ",
    "access_key=" + "a1." * 20 + " ",
    "--token a1 ",
    "-u a:",
    "://:",
    ":\\\\/\\\\/:",
    ":\\",
    "eyJ",
    'password\\"',
    "password:\\t",
    "token=abcde'f",
    "-u=",
    "token:\n",
    'token:\\n\\\\"→Pwd=A|',
    '"-token:","-x1',
    "**Password:**x1",
    "**Password:** x1",
    "**Password**:x1",
    "password'x1",
    "passphrase=",
    "\n| Token | **a1B2|x1",
    "Pwd=**.pass1→]",
    "<password>token:</",
    "mysql mysql 1→**",
    "mysql",
    "mariadb",
    "sshpass a ",
    "→;|token|",
    'login a password "-token:',
    '**token:**\\u00a0"x1',
    'password\\u00a0"x1',
    "Abc: -----BEGIN PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----" + "A" * 39 + " ",
    "-----BEGIN PRIVATE KEY-----" + "A" * 40 + "\\n" + "A" * 20 + " ",
    "-----BEGIN PRIVATE KEY-----" + "12 ab, " * 40,
    "hooks.slack.com/services/",
    "hooks.slack.com\\/a\\/" + "a" * 19 + "\\\\",
    "discord.com/api/webhooks/123456789012345678/",
    "12345678:AA" + "a" * 34 + " ",
]


def _seconds(text: str) -> float:
    """The time of this process, not the clock: other work on a busy machine does not count."""
    started = time.process_time()
    scrub(text)
    return time.process_time() - started


@pytest.mark.parametrize("unit", SLOW)
def test_a_megabyte_made_to_be_slow_is_not(unit):
    """A queue row has up to 1 MB. Each of these takes 0.03 to 0.6 s, twice that when the machine
    is busy; a rule that starts over at every position takes minutes, so the shorter texts come
    first. The two letters at the end are there because some rules only fail when they see it."""
    for size, limit in ((20_000, 0.3), (100_000, 0.6), (1_000_000, 2.0)):
        assert _seconds((unit * (size // len(unit) + 1))[:size] + " z") < limit, size


@pytest.mark.parametrize("name", FORMS)
def test_no_short_text_takes_long(name):
    """Where one character fits two branches of a rule, the time doubles with each of them. In the
    rule for a URL that was the apostrophe: 24 of them took four seconds, and a request line with
    60 would have stopped the server for good."""
    before = FORMS[name][0].split("%s")[0]
    for unit in ("'x", '"x', "`x", "\\'x", '\\"x', "\\x", "1a", "$a", "a.", "**a", "(a", "a "):
        assert _seconds(f"{before}x{unit * 24} z") < 0.5, unit
