# One public address for the connector and the web page

Since 2026-12-21 both are at `https://kb.example.com`. The Cloudflare tunnel looks at the path and
decides who answers:

| Path | Container | What it is |
|---|---|---|
| see the rule below | `kb-mcp-public:8321` | the connector (`/mcp`) and its Google sign-in |
| everything else | `kb-web:8323` | the web page |

`api.example.com` has its own entry in the tunnel, `http://kb-rest:8322` without a path: that is REST, which the
session hooks of every other machine use. The web page's earlier address, `web.example.com`, is not used any more
and nothing forwards from it.

## The rule

In the Cloudflare dashboard, public hostnames of the tunnel, `kb.example.com` has two entries, in this order:

1. `http://kb-mcp-public:8321` with this path:

   ```
   ^/(mcp|authorize|token|register|revoke|consent|auth/callback|\.well-known)(/|$)
   ```

2. `http://kb-web:8323` without a path.

`tests/test_public_address.py` reads the rule from this file. It fails if the connector gets a path that the
rule misses, or the web page gets one that the rule takes away from it. Then change the rule here **and** in
Cloudflare. Upgrading `fastmcp` or `mcp` is the likely moment for that.

## Google

The OAuth client needs both redirect addresses:

- `https://kb.example.com/auth/callback` for the connector
- `https://kb.example.com/auth/google/callback` for the web page (sign-in, and connecting Google Drive)

While Google calls the app "Testing", it lets in only the accounts on its list of test users
([SHARING.md](../SHARING.md) §6).

## What sharing an address means

Both now have the same origin in the browser. So the web page may run only its own script files
(`kbweb.browser_rules`): no template may contain a script or an `on…=` attribute, and pictures from other
sites do not load. The connector does not accept cookies, so the web page's session is worth nothing there.

## Back to two addresses

Set `KB_WEB_PUBLIC_URL` in `.env` to the other address, give that address an entry in the tunnel, and add its
`/auth/google/callback` to the Google client. Then run `make deploy`.
