"""kbweb — the web page over kbcore (Starlette + Jinja, PLAN.md §6b).

Invariant 11: knowledge is written only through ``views_write``, which imports
exactly five kbcore functions; what is saved there stays out of search until the
owner promotes it. Every other view reads, apart from the owner's settings
(shares, backups, session mail), which are authorization, not knowledge.
Access is gated by a signed session cookie (see kbweb.auth).
"""
