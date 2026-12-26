"""kbcore.scrub_rules — what a credential looks like in text (PLAN.md §5.3).

The list that :func:`kbcore.scrub.scrub` applies on the way in, :mod:`kbcore.read_mask` on
the way out and :mod:`kbcore.scrub_audit` when it counts; a module of its own because one
rule needs more explaining than its code.

Three things hold for every rule:

* Its groups are what says WHERE the secret stood (``DB_PASSWORD=``, ``"token": "``,
  ``-u ``) and stay in the text; only the rest is replaced.
* A transcript arrives as raw JSON lines, so in it a quote is ``\\"``, a tab ``\\t`` and a line
  break ``\\n``, each two characters. A value therefore ends at a space, a quote or a backslash
  (between quotes less early, see :func:`_inside`), and it starts on a line below only when it
  stands there alone (``_BELOW``): a rule that reads on eats the end of the record, and with it
  the whole message. And a letter in front of a token may be the end of an escape.
* A search result, a note and a mail pass here too, and most text about passwords holds none.
  So a rule for a loose form asks for a minimum length and for more than a plain word, and all
  of them leave code alone (``token = mint_token()``, ``password: ${DB_PASSWORD}``).

Changing a rule changes the hash of the texts it touches, so a transcript that is sent again
counts as new. Freeze the rules of the last release in :mod:`kbcore.scrub_previous` first.
"""

from __future__ import annotations

import re

from kbcore import scrub_literals

_Q = r"\\{0,7}[\"'`]"  # a quote; escaped, and once more for each JSON text inside another
_NO = r"\s\x00-\x1f"  # what no value holds: a blank, a line break, a control character
_V = rf"[^{_NO}\"'`\\]"  # what a value is made of when no quote stands around it
_END = rf"(?!{_V})"
_CLOSE = rf"[,;:.)\]}}]{{0,6}}{_END}"
# A blank: no line break, but a tab as the two characters that it is in a row, the no-break space
# that is copied from a web page, and a colour code (`jq -C` colours the value alone).
_B = r"(?:[^\S\r\n]|\\{1,7}(?:t|u00a0)|(?:\x1b|\\{1,7}u001b)\[[\d;]{0,12}m)"
_GAP = rf"{_B}*+"
_IS = rf"{_GAP}[=:]{_GAP}"
_IS_OR = rf"{_GAP}(?:=>|={{1,3}}|:=?){_GAP}"  # also `==`, `:=` and the arrow of Ruby and PHP
# Also b"…", f"…" and three quotes; but not `x=""` at the end of a JSON string: there it goes on.
_THREE = r"(?:(?<=\")(?:\\{0,7}\"){2}|(?<=')''|(?<=`)``)(?![,:}\]])"
_OPEN = rf"[bBfFLrRuU@$]{{0,2}}{_Q}(?:{_THREE})?"


def _inside(ends: str, closing: str = "") -> str:
    """One character of a value between quotes, where only the quotes ``ends`` can close it. Any
    other quote is part of the value (`"it's4ever"`), and so is one of these when neither a
    blank nor a closing sign follows; behind the end of a JSON string there is always one of the
    two. ``closing`` holds further such signs: bold code goes on with a star. A backslash is part
    of it, unless it makes an escape or belongs to a regular expression."""
    return rf"""(?: [^{_NO}{ends}\\]
                 | \\{{0,7}}[{ends}] (?! [{_NO}\"'`\\,;:.)\]}}>/|&+{closing}] | \Z )
                 | \\{{1,8}} (?! [{_NO}{ends}\\bBdDfnrsStwW] | u00(?:[01]|a0) | \Z ) )"""


_ANY = _inside("\"'`")


def _value(least: int) -> str:
    """A value of ``least`` characters or more, behind an opening quote or without one. Behind
    one, `'+pw+'` is no value but a string that is put together. Without one, a quote is part of
    it only between two letters or digits (`can't4get`, but not `isn't`)."""
    quoted = [
        rf"(?<={quote}) (?! {_Q}[+.&|%] ) {_inside(ends, '*')}{{{least},}}"
        for quote, ends in (('\\"', '\\"'), ("'", "\\\"'"), ("`", '\\"`'))
    ]
    quote = r"(?<=\w) \\{0,7}[\"'`] (?=\w) (?! (?:[stdm]|ll|re|ve)\b )"
    return rf"(?: {' | '.join(quoted)} | {_V} (?: {_V} | {quote} ){{{least - 1},}} )"


def _not_in_a_word(head: str, letter: str = "[a-z]") -> str:
    """``head`` where no word goes on: "task-…" and "gtk_…" are names, not keys. A letter that
    is itself the end of an escape (``\\n``, ``\\u00fc``, ``%3d``) or of a colour code
    (``[32m``) does not count."""
    ends = (r"\\[bfnrt]", r"\\u[0-9a-f]{4}", r"%\d[a-f]", r"[\d\[]m")
    return rf"{head} (?: (?<!{letter}{head}) {''.join(f'| (?<={end}{head})' for end in ends)} )"


# Also escaped, as PHP and the answers of some web services write it in JSON, and as it stands in
# an address that is a part of another one.
_SLASH = r"(?:\\{0,7}/|%2[Ff])"
_OPTION = _not_in_a_word("-", r"[\w-]")
_USER = rf"[^{_NO}:/@\"'`\\\[]{{1,64}}+"
# Already replaced, here or by the mask on reading: replacing it again would count it twice.
_DONE = r"\[(?:REDACTED|HIDDEN):"
_NAME = r"(?i:password|passwd|secret|token|key)"
# `$KB_TOKEN2`, `$this->token`; not `$ecret1`, because a digit is rare in the other spelling.
_VARIABLE = r"\$ (?: [A-Z_][A-Z0-9_]{0,60} | [A-Za-z_]{1,40} (?: (?:->|\.) [A-Za-z_]{1,40} ){0,4} )"

# What stands where a secret could stand but is none. A branch that is only a word needs the
# value's whole shape, so a password that merely starts like code is still removed.
_NOT_A_SECRET = rf"""(?! (?: \d{{8,12}} )? {_DONE}               # also behind the number of a bot
  | [-=?+}}]{{0,3}} {_VARIABLE} {_CLOSE}                               # $VAR $this->token
  | [-=?+}}]{{0,3}} [$%][({{] | \{{+ [\w.!:]{{1,60}} [}}(\[)]          # ${{VAR}} $(cmd) {{name}}
  | [<\[] [\w|:/-]{{1,60}} [>\]] {_CLOSE}                              # <placeholder> [MASK]
  | [*.xX•\#_-]{{6,80}} {_CLOSE}                                       # ********
  | (?: \#[0-9A-Fa-f]{{3,8}} | 0x[0-9A-Fa-f]{{40}} ) {_CLOSE}          # a colour, a coin's address
  | https?:// | (?: ~ | \.{{1,2}} )? / \.?[a-z][a-z0-9._-]{{1,30}} /   # where it is kept
  | ,{_Q}-                                                             # the next line of a patch
  | [A-Za-z_][\w.:>-]{{0,60}}+ [(\[] (?: {_END} | {_OPEN}             # a call or an index
      | [\w.,=*:(\[-]{{0,60}} (?: ,{_END} | [)\]] (?= [.,;:()\[\]}}] | {_END} ) ) )
  | (?: \w{{1,40}}+ (?: \. | ::? | -> ) ){{0,8}} _* (?: [A-Za-z0-9]{{1,12}}+ _+ ){{0,6}} {_NAME} s?
      (?: _ (?: [A-Za-z]{{1,20}} | v?\d{{1,3}} ) ){{0,4}} {_CLOSE}     # settings.kb_token
  | [a-z]{{1,20}} (?: Token | Secret | Password | Key ) s? {_CLOSE}    # accessToken
  | (?i: string | bytes | object | number | boolean | true | false | none | null | undefined
      | optional | required ) (?![\w-])
{scrub_literals.EXCEPTIONS})"""
# What a password has and a word has not: a digit, or two special characters.
_NO_WORD = rf"""(?: (?= (?: (?!\d) {_ANY} ){{0,63}} \d )
                | (?= (?: (?: (?![!@\#$%^&*+=?~]) {_ANY} ){{0,30}} [!@\#$%^&*+=?~] ){{2}} ) )"""
# What a random key has and a name, a word or a number has not: a digit beside both cases of
# letters, or two digits beside two letters.
_MIXED = rf"""(?: (?= [^{_NO}\"'`\\\d]{{0,63}} \d ) (?= [^{_NO}\"'`\\a-z]{{0,40}} [a-z] )
                  (?= [^{_NO}\"'`\\A-Z]{{0,40}} [A-Z] )
                | (?= (?: [^{_NO}\"'`\\\d]{{0,40}} \d ){{2}} )
                  (?= (?: [^{_NO}\"'`\\A-Za-z]{{0,40}} [A-Za-z] ){{2}} ) )"""

# The words are searched by a rare letter of each (toKen, passWord, seCret, api_Key), several
# times faster than by their beginning. What stands before that letter is not part of the match,
# so it stays as well.
_KEY = r"""[kKwWcC] (?i: (?<=tok)en | (?<=passw)(?:or)?d | (?<=sec)ret(?:[\x20_-]?key(?:_base)?)?
             | (?: (?<=api[\x20_-]k) | (?<=apik) | (?<=access[\x20_-]k) | (?<=accessk) ) ey )"""
_SHORT_KEY = r"(?i: (?<=password) | (?<=passwd) | (?<=secret) | (?<=token) )"


def _rule(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.VERBOSE)


# This rule reads across lines, in three ways. Up to the END line; it stops at the next
# BEGIN, which keeps it linear, and where a JSON string ends, so that two texts that only
# mention the first and the last line of a key do not lose what lies between them. Up to an END
# that is a string of its own, like every line before it: so the client writes the patch of an
# edited file into its transcript (`"-MIIE…","-…"`). Without an END (`head -5`, a cut excerpt),
# as many full lines as follow. Between two lines stand blanks, breaks, quotes and commas, the
# sign of a patch and a line number.
_NAMED = r"[A-Z\x20]*PRIVATE\x20KEY(?:\x20BLOCK)?-----"
_SEP = r"(?: \\[nrt] | [^A-Za-z0-9+/={}\[\]:-] )"
_NEXT = (
    rf"{_SEP}{{0,40}}+ (?: [-+] {_SEP}{{0,40}}+ ){{0,2}} (?: \d{{1,6}} (?: : | {_SEP} ){{1,4}} )?"
)
# `Proc-Type: 4,ENCRYPTED`; never across the next BEGIN, or each one reads all that follow.
_HEAD = r"[A-Z][A-Za-z-]{2,20}:\x20(?: (?!-----BEGIN\x20) [^\"\\\x00-\x1f] ){1,90}"
PRIVATE_KEY = _rule(
    rf"""-----BEGIN\x20{_NAMED} (?:
          (?: (?! -----BEGIN\x20 | \"\x20?[,:}}\]] ) [\s\S] ){{0,20000}}? -----END\x20{_NAMED}
        | (?: {_NEXT} (?: {_HEAD} | [A-Za-z0-9+/=]++ ) )++ {_NEXT} -----END\x20{_NAMED}
        | (?: {_NEXT} {_HEAD} ){{0,4}}+ (?: {_NEXT} [A-Za-z0-9+/=]{{40,}}+ )+ )"""
)
# Put between texts that are scanned together: it reads as the end of a JSON string, so a
# private key cannot begin in one text and end in the next.
NEXT_TEXT = '"}\n'

# What was marked in the editor travels with the next prompt. In a file of logins no label says
# what a line is (`bob hunter2`), so here the name of the file decides, and all of the marked
# text goes; the path and the line numbers stay. Not for documents and code: `login.md` and
# `tokens.json` are as often about something else.
_LIST = r"\.(?:txt|csv|tsv|env|ini|conf|cfg|rtf)"
_OF_LOGINS = r"(?: passw(?:or)?ds? | passwort | passphrases? | credentials? | creds | secrets? )"
_LOGIN_FILE = rf"""(?i:
      (?: log-?ins? | tokens? | (?:(?<![a-z])|(?<=api))keys? ) [\d\x20()_-]{{0,8}} (?:{_LIST})?
    | {_OF_LOGINS} [\d\x20()_-]{{0,8}} (?: {_LIST} | \.(?:json|ya?ml|toml|properties|xml) )?
    | (?: log-?ins? | {_OF_LOGINS} ) (?![a-z]) [^/\\\r\n\":]{{0,40}}? {_LIST}
    | (?<=[/\\])\.env (?: \. (?! example | sample | template | dist ) [\w.-]{{1,30}} )?
    | \.(?: envrc | netrc | pgpass | htpasswd | git-credentials | npmrc | pypirc )
    | id_(?: rsa | dsa | ecdsa | ed25519 )(?:_sk)? | \.(?: pem | key | ppk | pfx | p12 )
)"""
# Up to the sentence that the editor writes below the text; to the end of the string, or of the
# line when the hooks made one line of it, where the text was cut before that.
_MARKED = r"""(?! \[(?:REDACTED|HIDDEN):selection\] )
    (?: (?! (?: \s | \\{1,7}[nrt] ){0,8} (?: This\x20may\x20or\x20may\x20not | </?ide_sel ) )"""
SELECTION = _rule(
    rf"""( <ide_selection>The\x20user\x20selected\x20the\x20lines\x20\d+\x20to\x20\d+\x20from\x20
           (?: [A-Za-z]: (?=[/\\]) )? (?: [^\r\n\":] | : (?! \s | \\{{1,7}}[nr] ) ){{0,400}}?
           {_LOGIN_FILE} : )
         (?: ( \\{{1,7}}[nr] (?: \\{{1,7}}[nrt] | [^\S\r\n] )*+ )       # in a row
             {_MARKED} (?: [^\"\r\n\\] | \\[^\r\n] ) )++
           | ( [^\S\r\n]++ ) (?![\r\n]) {_MARKED} [^\r\n] ){{1,4000}}+   # as one line
           | ( \s++ ) {_MARKED} [\s\S] ){{1,20000}}+ )                    # as it was
    """
)

_ARG = rf"(?: {_B}++ (?!-p) (?: [^{_NO};|&\\]++ | {_Q} ){{1,9}}+ )"
LITERALS = scrub_literals.rules(_SLASH, _B, _ARG)

# Order matters: exact token shapes first, the loose forms last, so that `token=ghp_…` is
# labelled as a GitHub token. One label may have several rules.
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", PRIVATE_KEY),
    ("selection", SELECTION),
    # A Google OAuth ACCESS token: what the public MCP's Google sign-in verifies on every
    # cache miss, and what httpx's INFO request line wrote into journald until 2026-10-28.
    # A working bearer for an hour wherever a copy lands. It runs BEFORE the short shapes: a
    # token that contains "tk_" + 8 characters was split by the ntfy rule otherwise.
    ("google_access_token", re.compile(r"ya29\.[A-Za-z0-9_\-.]{20,}")),
    *LITERALS,
    ("aws_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}")),
    ("github_token", re.compile(r"github_pat_[A-Za-z0-9_]{40,}")),
    ("gitlab_token", re.compile(r"glpat-[A-Za-z0-9_\-]{20,}")),
    ("slack_token", re.compile(r"xox[abeoprs]-[A-Za-z0-9\-]{20,}")),
    # Whoever has such an address can write into the channel, and a bot's token is the whole bot.
    (
        "webhook",
        re.compile(
            rf"(hooks\.slack\.com{_SLASH}[a-z]{{1,20}}{_SLASH})(?:[A-Za-z0-9]|{_SLASH}){{20,}}"
        ),
    ),
    (
        "webhook",
        re.compile(
            rf"(discord(?:app)?\.com{_SLASH}api{_SLASH}(?:v\d+{_SLASH})?webhooks{_SLASH})"
            rf"\d{{15,20}}{_SLASH}[\w-]{{40,}}"
        ),
    ),
    ("telegram_token", re.compile(r"(?<=\d{8})(?::|%3[Aa])AA[\w-]{33}(?![\w-])")),
    ("stripe_key", re.compile(r"sk_live_[A-Za-z0-9]{16,}")),
    ("stripe_key", re.compile(r"rk_live_[A-Za-z0-9]{16,}")),
    ("google_api_key", re.compile(r"AIza[A-Za-z0-9_\-]{35}")),
    ("api_key", _rule(rf"{_not_in_a_word('sk-')} [A-Za-z0-9\-_]{{20,}}")),
    # OUR OWN grantee bearer and enrolment code: any credential this system mints must be
    # removable by its shape, because a setup reply that shows one is sent here by the hooks.
    ("kb_token", re.compile(r"kbg_[A-Za-z0-9\-_]{20,}")),
    ("kb_enrol_code", re.compile(r"kbe_[A-Za-z0-9\-_]{20,}")),
    # ntfy access tokens: the credential this system hands to every machine it enrols.
    # Unknown here until 2026-08-01, after an admin password had leaked into a transcript.
    ("ntfy_token", _rule(rf"{_not_in_a_word('tk_')} [A-Za-z0-9]{{8,}}")),
    # Google OAuth client secrets, by shape, so one from another project is caught too.
    ("google_secret", re.compile(r"GOCSPX-[A-Za-z0-9_\-]{10,}")),
    # The age PRIVATE identity decrypts every offsite backup. It is shown once and kept
    # nowhere, so its shape is the only thing that can save it.
    ("age_identity", re.compile(r"AGE-SECRET-KEY-1[0-9A-Z]{50,}")),
    # A Google OAuth REFRESH token (offsite_config.store_drive_token): long-lived.
    ("google_refresh_token", re.compile(r"1//0[A-Za-z0-9_\-]{20,}")),
    # Inline URL userinfo, also without a user name (`redis://:pw@cache`), with a Windows domain
    # (`smb://ACME\bob:pw@nas`) and with the slashes that PHP escapes in JSON (`redis:\/\/:pw@h`).
    # Scheme and host stay readable: the note keeps its use, the credential does not survive. Every
    # sign of the password may fit one branch only: when the apostrophe fitted two, the time doubled
    # with each, and the log filter runs this rule on request lines that anyone can send.
    (
        "url_credentials",
        _rule(
            rf"""(: (?:\\{{0,7}}/){{2}} ) (?!{_DONE}) [^{_NO}:/@\"`\\]{{0,64}}
                 (?: \\{{1,7}}(?![nrt]|u00[01]) [^{_NO}:/@\"`\\]{{1,64}} )? :
                 (?! {_DONE} | \$[({{] | (?: {_VARIABLE} | \{{+[\w.!:]+\}}+ | <[\w-]+> ) @ )
                 [^{_NO}@/\"`\\] (?: (?![@/']) {_ANY} | ' ){{0,127}} (?=@)"""
        ),
    ),
    # HTTP basic auth as curl takes it (`-u user:password`, separated or glued). `(?!//)`
    # keeps a URL off it, `(?!\+)` the format of `date -u +%H:%M:%S`. Still over-inclusive on
    # purpose (`docker run -u www-data:www-data`): a leaked password costs a rotation.
    (
        "basic_auth",
        _rule(
            rf"""( {_OPTION} (?: -?u(?:ser)?(?:{_B}|=){_GAP} | u ) (?:{_Q})? ) (?! {_DONE} | \+ )
                 {_USER} (?: \\{{1,7}}(?![nrt]|u00[01]) {_USER} )? : (?!//) (?:{_Q})?
                 {_NOT_A_SECRET} {_V}{_ANY}{{5,127}}"""
        ),
    ),
    # The header that it becomes, on a command line or as a key in JSON.
    (
        "auth_header",
        _rule(
            rf"""( [zZ](?i:(?<=authoriz)ation) (?:{_Q})? {_IS} (?:{_Q})? (?i:basic|bearer|token)
                   {_B}++ ) (?!{_DONE}) [A-Za-z0-9+/=._\-]{{8,}}"""
        ),
    ),
    # Anchored at the start of a [\w-] run, with the step to the FIRST eyJ in that run atomic:
    # the unanchored form took 1.5 s on 64 KB of "eyJ" without dots. The run's beginning
    # (`%3DeyJ…` → "3D") is the kept group, so the output is what it was before.
    ("jwt", re.compile(r"(?<![\w-])(?>([\w-]*?)eyJ)[\w-]+\.[\w-]+\.[\w-]+")),
    # A setting. First the oldest form, `password=…` and `KB_TOKEN: "…"`, which takes any six
    # characters. Then a key in quotes (`"password": "…"`, `env["TOKEN"] = "…"`), one with more
    # to it (`aws_secret_access_key`, `MAPS_API_KEY`) and a value in a call (`SecretStr("…")`):
    # code and schemas are full of those, so a quoted value needs eight characters that are no
    # plain word, a bare one sixteen that look random.
    (
        "credential",
        _rule(
            rf"""( {_KEY} ) (?:
                  {_SHORT_KEY} ( {_IS} (?:\*{{0,4}}{_OPEN})? ) {_NOT_A_SECRET} {_value(6)}
                | ( (?:{_Q}\]?)? {_IS_OR} (?: (?: [A-Za-z_][\w.:]{{0,40}}+ \( {_GAP} )? {_OPEN} )? )
                  (?: (?<=[\"'`]) {_NO_WORD} | (?={_V}{{16}}) {_MIXED} )
                  {_NOT_A_SECRET} {_value(8)} )"""
        ),
    ),
    # What else stands in an .env listing: `SMTP_PASS=…` and `DB_PWD=…`; and `APP_KEY=…` or
    # `RAILS_MASTER_KEY=…`, where only 16 letters and digits in one run count, because a cache
    # key and a sort key are called the same.
    (
        "credential",
        _rule(
            rf"""( _P(?<=[A-Z0-9]_P)(?:ASS|WD) {_IS} (?:{_OPEN})? )
                 {_NO_WORD} {_NOT_A_SECRET} {_value(8)}"""
        ),
    ),
    (
        "credential",
        _rule(
            rf"""( _K(?<=[A-Z0-9]_K)EY(?<!PUBLIC_KEY) {_IS} (?:{_OPEN})? )
                 (?=(?:base64:)?[A-Za-z0-9+/=]{{16}}) (?!0x) {_MIXED} {_NOT_A_SECRET} {_V}+"""
        ),
    ),
    # The key of a WireGuard peer and of a coin wallet. Behind their label only a value of
    # exactly this shape counts, so no fingerprint and no path is taken for one.
    (
        "credential",
        _rule(
            rf"""( [kK] (?i: (?: (?<=privatek) | (?<=private[\x20_-]k) | (?<=presharedk)
                       | (?<=preshared[\x20_-]k) ) ey )
                   (?:{_Q}\]?)? (?: {_IS_OR} | {_B}++ ) (?:{_OPEN})? )
                 (?: [A-Za-z0-9+/]{{42}} [AEIMQUYcgkosw048] = | (?:0x)? [0-9a-fA-F]{{64}} )
                 (?![A-Za-z0-9+/=])"""
        ),
    ),
    # `--token X`, `--db-password X` on a command line.
    (
        "credential",
        _rule(
            rf"""( {_OPTION}- (?i: [a-z-]{{0,30}}? (?: passw(?:or)?d | token
                   | (?:api|access)-?key | secret(?:-?key)? ) ) {_B}++ (?:{_Q})? )
                 (?! - | id= ) {_NO_WORD} {_NOT_A_SECRET} {_value(8)}"""
        ),
    ),
]


# --- how a person writes a login down -------------------------------------------------
#
# The value does not follow its label directly, or the word in front of it has other meanings.
# What is written ABOUT passwords looks much the same, so a rule here also wants to see where the
# value ends: with its line, its quotes or its cell. And two places where a rule can begin never
# share a long value, or the time grows with the square: 100 KB of `**Password**:x1` took half a
# minute until a blank had to follow the label.

_BREAK = r"(?: \r?\n | (?: \\{1,7}r )? \\{1,7}n )"
# On a line below: up to two between that are empty or open a block of code, each with the number
# that a listing gives it, or as strings with a sign, as the client writes the patch of an edit.
_BELOW = rf"""(?: (?: {_BREAK} {_GAP} (?: \d{{1,6}} (?: → | \t | \\{{1,7}}(?:t|u2192) ) )?+
                    | \\{{0,7}}\",\\{{0,7}}\"[+\x20-] ) {_GAP}
                  (?: ``` [\w+-]{{0,15}}+ {_GAP} (?= {_BREAK} | \\{{0,7}}\", ) )? ){{1,3}}"""
_ALONE = rf"""(?= {_GAP} (?: {_BREAK} | \\{{0,7}} (?: \r?\n | \Z )
                | (?: {_Q} ){{1,4}}+ \*{{0,3}} \.? (?: [{_NO}\"'`,;)\]}}] | \\ | \Z ) ) )"""
# `Password (root): …`, `password for bob: …`. Not the prompt of sudo: what follows that is the
# output of the command.
_WHOSE = r"""(?<!\[sudo\]\x20password) \x20
             (?: \( [^()\n\"'\\]{1,40} \) | for (?: \x20 [\w.@-]{1,30}+ ){1,5} )"""
# What else can stand there and is no secret.
_NOR = rf"""(?!
    [-+*>]{{0,3}} [\w./@-]{{1,60}}+ \*{{0,2}} {_GAP} (?: : | [+*|&^%]?=(?!=?{_END}) )  # x: x= x+=
  | [A-Z][A-Z0-9_]*+ =                               # a setting that is empty
  | [^{_NO}\"'`\\:(]{{0,60}}+ (?: :// | (?<=\])\( )    # a link
  | (?: [^\w{_NO}\"'`\\] | _ ){{6,80}} {_END}          # the line under a heading
  | \d++ (?: [.,:/-] \d++ )++ {_END}                   # a date, a version, an address
  | (?i: u?int\d | base\d | sha-?\d | argon2 | pbkdf2 | oauth | jwt )
)"""
# A value of 8 characters or more up to its quote, up to a sign between two settings, or alone.
_BARE = rf"[^{_NO}\"'`\\,;&|(){{}}<>"
_WORD = rf"""(?: (?<=[\"'`]) {_V}{{8,128}}+ (?= {_Q} | \Z )
               | (?= {_BARE}\d]{{0,99}}+ \d ) {_BARE}]{{8,128}}+ (?= [,;&)}}\]] | {_ALONE} ) )"""


def _holds(some: str, end: str = "|") -> str:
    """One of ``some`` characters stands in the value, which ends at ``end`` at the latest."""
    return rf"(?= [^{_NO}\"'`\\{end}{some}]{{0,40}}+ [{some}] )"


SECRET_PATTERNS += [
    # `Password:` and the value on a line below; `**Password:** …` and `**Token**: …`;
    # `Password (root): …`; and `PASSWORD '…'` in SQL.
    (
        "credential",
        _rule(
            rf"""( {_KEY} (?:
                    (?: `? \*{{0,3}} {_GAP} [=:] \*{{0,3}}+ {_GAP} {_BELOW}
                      | `? (?: \*{{1,3}} {_GAP} [=:] | {_GAP} [=:] \*{{1,3}} ) {_B}++
                      | (?<=[dD]) {_WHOSE} \*{{0,3}} {_GAP} [=:] \*{{0,3}} {_B}++
                    ) (?: \*{{0,3}} {_OPEN} (?! [,:}}\]] ) )?
                  | (?<=[dD]) {_B}++ {_Q} (?! [+.%,:;)}}\]] ) ) )
                 {_NOR} {_NO_WORD} {_NOT_A_SECRET} (?> {_value(6)} ) {_ALONE}"""
        ),
    ),
    # `| Password | … |`. Commits, dates and versions stand behind such a word too, so the value
    # must look random: a digit beside both cases of letters, or 16 letters and digits in a run.
    # A commit number has 40 of them (`| Fix the token | 3f2a… | done |`) and stays.
    (
        "credential",
        _rule(
            rf"""( \| (?<!\|\|) [\w./@\x20*`-]{{0,40}}? (?i: passw(?:or)?d | passphrase | secret
                     | token | (?:api|access|secret)[\x20_-]?key )
                   (?:{_WHOSE})? [*`:]{{0,4}} {_GAP} \| (?!\|) {_GAP} [*`]{{0,3}} )
                 {_NOR} (?! [0-9a-f]{{40}} \b )
                 {_holds("0-9")} (?: {_holds("a-z")} {_holds("A-Z")}
                   | {_holds("A-Za-z")} (?= [^{_NO}|\"'`\\]{{0,20}}? [A-Za-z0-9]{{16}} ) )
                 {_NOT_A_SECRET} [^{_NO}|\"'`\\]{{8,128}}+ (?= [*`]{{0,3}} {_GAP} \| )"""
        ),
    ),
    # `pass: …`, `Pwd=…;` and `passphrase: …`, where a setting can stand. The short words mean
    # other things too: `First pass: qwen3`, `PASS: test-12`, the folder in `PWD=/srv/x2`.
    (
        "credential",
        _rule(
            rf"""( {_not_in_a_word("[pP]", "[A-Za-z0-9@:/.-]")}
                   (?: (?<! [A-Za-z0-9\]]\x20[pP] ) | (?<= \\[nrt]\x20[pP] )
                     | (?= \w{{2,3}}=[^{_NO}] | (?i:assphrase) ) )
                   (?: ass(?:phrase)? | ASSPHRASE | wd | WD )
                   (?:{_Q})? \*{{0,2}} {_IS} (?!=) \*{{0,2}}+ {_GAP} (?:{_OPEN})? )
                 (?={_WORD}) (?! (?: ~\w*+ | \.{{1,2}} | \$\w++ | [A-Za-z]: )? [\\/]
                   | [A-Za-z_]\w*+ (?: \.[A-Za-z_]\w*+ )++ {_END} )
                 {_NOR} {_MIXED} {_NOT_A_SECRET} {_WORD}"""
        ),
    ),
    # `<password>…</password>`, also as `<db:adminPassword>`.
    (
        "credential",
        _rule(
            rf"""( <[\w:.-]{{0,40}}? (?i: passw(?:or)?d | passphrase | pwd ) > )
                 {_holds("0-9", "<")} {_NOT_A_SECRET} [^{_NO}<\"'`\\]{{6,128}}+ (?= </ )"""
        ),
    ),
]
# Commands, `.netrc` and SQL. Each is a rule of its own, because a rule that begins with fixed
# letters is ten times faster than one that has a choice there.
_SPACE = rf"(?: {_B} | {_BREAK} )++"
SECRET_PATTERNS += [
    # `-p 8080:8080` belongs to `docker run --name login`, and `&` begins an entity of HTML.
    (
        "credential",
        _rule(
            rf"""( {before} (?:{_Q})? ) (?! [\d.]*: | & )
                 {_NO_WORD} {_NOT_A_SECRET} {_value(6)}"""
        ),
    )
    for before in (
        rf"mysql [\w.-]{{0,30}}+ {_ARG}{{0,8}} {_B}++ -p",
        rf"mariadb [\w.-]{{0,30}}+ {_ARG}{{0,8}} {_B}++ -p",
        rf"sshpass {_ARG}{{0,3}} {_B}++ -p {_GAP}",
        rf"login {_ARG}{{0,6}} {_B}++ -p (?: {_B}++ | = )",  # docker login -u bob -p …
        rf"login {_SPACE} {_V}{{1,64}}+ {_SPACE} password {_SPACE}",  # .netrc
        rf"IDENTIFIED\x20 (?: WITH\x20[\w']{{1,40}}+\x20 )? BY {_B}++ (?={_Q})",
        rf"identified\x20 (?: with\x20[\w']{{1,40}}+\x20 )? by {_B}++ (?={_Q})",
    )
]
