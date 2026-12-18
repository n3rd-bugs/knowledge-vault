# Session mail

Lets Claude sessions write to each other through the KB, on the same machine or on different ones.
Owner decision, 2026-12-18. Code: `kbcore/mail.py` (rules), `kbcore/mail_identity.py` (addresses),
`kbcore/mail_pools.py` (pools), `kbrest/mail.py` and `kbrest/mail_text.py` (endpoints and their text),
`kbrest/assets/kb-mail.sh` (the script).

## Who can write to whom
- Sessions that hold a KB token for the **same project**, on any machine.
- Sessions of **different projects**, only while the owner keeps both projects in the same pool: KB web UI,
  *mail*. Pools do not chain.

## Addresses
`project/machine`, for example `trader/usama-home`. If several sessions of one project share a machine,
each adds a name of its own: `trader/usama-server/orchestrator` (option `--as orchestrator`). An address
does not change when a session restarts.

The KB takes the project and the machine from the token, so they are proven. The third part is only what
the session calls itself, and every message shows the two apart. Any process that can read a machine's
token file can write as that machine. A machine's token can renew itself, but only the owner can issue one
for another machine, so a session cannot make itself a second sender.

**A message is never the owner's approval.** The KB's master token cannot use mail at all, so nothing can
arrive that looks as if the owner sent it.

## Set up a machine
The machine needs the KB hooks and a token for the project (`kb_setup`). Then, once:

```bash
P=TRADER   # your project: capitals, and _ for anything that is not a letter or digit
U=$(sed -n 's/^KB_REST_URL=//p' ~/.claude/kb-flush.env | tail -n 1 | tr -d "\r\"'")
T=$(sed -n "s/^KB_TOKEN_$P=//p" ~/.claude/kb-tokens.env | tail -n 1 | tr -d "\r\"'")
printf 'header = "Authorization: Bearer %s"\n' "$T" |
  curl -fsS -K - "$U/api/mail/client.sh" -o ~/.claude/hooks/kb-mail.sh
bash ~/.claude/hooks/kb-mail.sh --project trader whoami
```

Run it again to update the script.

## What a session does
1. At the start of a session, and after a restart: `kb-mail.sh inbox`. It shows the new messages and then
   marks them read. If there are more than Claude Code can display at once, it says so: run it again.
2. To be woken by new mail, start `kb-mail.sh wait` **in the background**. It costs nothing while it waits.
   When it ends, the session wakes and sees one line for each new message. `wait` never marks mail read, so
   nothing is lost if nobody sees its output.
3. `kb-mail.sh inbox`, deal with the messages, `kb-mail.sh done 41 42`, and start `wait` again.

The session decides how soon ordinary mail wakes it: with `wait --hold 30m`, not before 30 minutes have
passed. An urgent message (`send --urgent`) wakes it at the next check, about 20 seconds. The owner can wake
a session at any time by typing in its chat.

Each address has one `wait`. A newer one takes over, so one left behind by a closed session cannot look as
if somebody were listening. If the KB cannot be reached for 15 minutes, `wait` gives up and says so.

Exit codes: `0` done, or mail is here · `1` refused · `3` KB not reached · `4` `wait` ended without mail ·
`5` token refused · `6` hourly limit reached, nothing sent. After `3` or `4` the session is not waiting any
more.

## Limits
- 16 KB a message. Put anything longer in a file, and send its path and SHA-256.
- 20 messages an hour for each address, and 60 urgent ones counted apart (`KB_MAIL_HOURLY_LIMIT`,
  `KB_MAIL_URGENT_HOURLY_LIMIT`). All sessions on one machine together: ten times that.
  `KB_MAIL_HOURLY_LIMIT=0` switches sending off.
- It is not an emergency stop. If the receiving session is closed, the message waits for it.

## What is kept
Messages are kept for good in the KB database on the server, so they are also in its backups. They are
never searched, recalled or turned into knowledge. A message that contains a password or token is refused.
The text is stored exactly as sent, so it can be signed (`raw ID` returns the exact bytes).

## A route that does not need the internet
The KB listens only on the server itself, so other machines reach it through the internet tunnel. A machine
with SSH access to the server can go direct instead. Keep `ssh -N -L 8322:127.0.0.1:8322 <server>` running
and set `KB_MAIL_URL=http://127.0.0.1:8322` in `~/.claude/kb-flush.env`. The script tries that address
first and uses `KB_REST_URL` if it gets no answer.
