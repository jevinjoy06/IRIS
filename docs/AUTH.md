# IRIS authentication

The hub accepts two kinds of credential:

| Credential | What it is | Use |
| --- | --- | --- |
| **OAuth device grant** (new, preferred) | Per-device, revocable grant. 15-minute signed access token + 30-day sliding refresh token that rotates on every use | Every client, agent and voice pipeline |
| **`IRIS_TOKEN`** (legacy) | One shared secret in `hub/.env` and every client's `config.json` | Bootstrap, the owner's browser sign-in, loopback, and any device you have not migrated yet |

Mode is set by `IRIS_AUTH_MODE` in `hub/.env`: `hybrid` (default, both work) or `oauth_only`
(see "Going oauth_only").

## First run, the hub machine, and pairing by code

**Token bootstrap.** At startup the hub checks `hub/.env` (via `paths.env_file()`). If `IRIS_TOKEN` is missing or blank
it generates `secrets.token_urlsafe(32)` and rewrites only that line (file created if absent; every other line, comment
and the order are kept; the old file is copied to `.env.bak-<timestamp>` first; temp file + `os.replace`; 0600 best
effort). It never overwrites a non-empty token, refuses a symlink or a file owned by someone else, and logs one line
(the path, never the value). Opt out with `IRIS_NO_BOOTSTRAP=1`. Tests never run it against the real file.

**Local owner.** Loopback is NOT enough (any local process can open a socket to 127.0.0.1, including a prompt-injected
tool call). The hub creates an owner-only secret file at start (`local_owner.key` in its data dir, 0600 / owner-only ACL,
never logged, listed in the file and shell protected lists). A request is the owner only if it is direct (loopback peer,
`Host` of `localhost` / `127.0.0.1` / `[::1]`, no `Forwarded` / `X-Forwarded-*` / `Tailscale-User-*`, no foreign `Origin`,
no cross-site fetch metadata) AND proves it can read that file: header `X-IRIS-Local: <secret>` (the Electron main process
reads the file and attaches it to `POST /api/oauth/local_grant`), or the cookie from the one-time browser visit: the hub
console prints `http://localhost:<port>/local-owner?code=...` once per start (single use; sets an HttpOnly SameSite=Strict
cookie). Without a readable secret file, or without the proof, loopback is just another peer that needs credentials. It
carries every scope and shows as `via: local`; a device that presents its own token is authenticated as that device (and
is closed when revoked). `IRIS_LOCAL_OWNER=off` disables it entirely. The Electron renderer never gets ambient trust (its
`file://` origin is refused): the main process fetches its own revocable grant once and stores it in `safeStorage`.
Tool calls (`curl`/`iwr`/`http_request`/`web_fetch`) aimed at the hub's own loopback port are refused.

**Pair a device.** Settings -> Devices & access -> **Pair a device** (admin) mints a ticket
(`POST /api/oauth/pair_tickets`): an 8-letter code like `BCDF-GHJK` (same alphabet as the device flow), the hub
address(es) to type, and a QR whose payload is `iris://pair?hub=<ws url>&code=<8 letters>&h=<hub id>`
(hub address + ticket + hub id `h=`, no long-lived secret; it is not a deep link and nothing opens it automatically).
The client refuses plaintext `ws://` unless the host is loopback, Tailscale (100.64.0.0/10), or `*.ts.net` (or `--insecure`), pins the hub id (QR `h=`, or the SIX per-pairing words you compare when you typed the address: they are made from the hub key AND the code, so the 48-bit public fingerprint is never the thing you compare), and stores nothing (revoking any grant already minted) on a mismatch. The pin is saved as `hub_id` in config. The plaintext rule is enforced on EVERY credential send and connect (pairing, refresh, revoke, the app handing a token to the page), not only while pairing; only an explicit `allow_insecure_hub` makes a public plaintext address acceptable.
The ticket works once, for 5 minutes, only while the dialog heartbeats (closing the dialog or **Cancel code** revokes
it; the dialog shows waiting -> `Device connected: <name>`). Only a hash is stored.

The new device runs `python clients/laptop/main.py --pair` (or `agent.py --pair`, `scripts/setup.py --client-only --pair`,
or the Electron first-run page) and types the hub address and code. It calls the public
`POST /oauth/pair/redeem {code, device_name, platform, client_id}` and receives the same grant as the device flow: a
15-minute access token, a rotating 30-day refresh token and the per-device `proof_key`, scope `client` (or `agent`;
never `admin`). It saves the refresh token (Electron `safeStorage`, Python keyring or `~/.iris` 0600) and the hub address,
and never asks again. The owner token never reaches the device. `also: "iris-agent"` returns the device-agent grant in
the same redemption (used by `setup.py --pair`).

Wrong pairing codes are only ever DELAYED, never refused (QA-LIVE-01: the right code must always work). Every redeem attempt
is evaluated. One guess per peer is in flight at a time (parallel requests queue behind it); after each wrong guess that peer's
NEXT guess waits 0.2 s, then 0.4, 0.8 ... doubling up to a 30 s cap (the count is forgotten after 10 quiet minutes and reset by
a correct code). A peer is its IPv4 address or its IPv6 /64 (aliases inside a /64 are free). The hub PC itself (loopback, shared
by every local process) pays a flat 0.25 s after a wrong guess and never escalates. A correct code from the same peer, or from any
other, succeeds at once on a fresh peer and after the delay on a peer that has just guessed wrongly (30 s for one earlier wrong
guess; behind N queued wrong guesses from the same address up to N x 30 s); the clients wait for it and show "the hub is still
checking an earlier try", never "too many attempts". The delay is a deadline stored on the peer, so dropping the connection or
flooding in parallel gains nothing. Requests queue FIFO and every one is evaluated in order: at most 64 may sleep per peer and
2000 hub-wide; only a peer over its own cap (or already holding 4 when the hub-wide cap is reached) is answered 429 `slow_down`
with `retry_after` WITHOUT being evaluated (nothing is locked or consumed; the same code works on the next try); another peer is
never affected. A loopback request that proves it is the hub PC's owner (`X-IRIS-Local` / local-owner cookie, or a valid owner
grant) has its own bucket, so a stray local script cannot hold the PC's own pairing. What remains: anyone behind the same NAT
address can still delay your guess behind theirs (no takeover). The per-peer table is capped at 20000 entries (LRU). Wrong guesses NEVER cancel an open ticket and no subnet is ever locked, so the owner's dialog and code survive
any storm. A hub-wide soft budget (60 wrong codes per minute) additionally adds an async delay (up to 3 s) to WRONG answers. One
warning (`oauth.pair_ticket_under_attack`) is logged when a ticket absorbs 40 wrong guesses.

Brute-force arithmetic: the space is 20^8 = 2.56e10 codes; a ticket lives 5 minutes and at most 3 are open, so one guess matches
at most 3 codes. With the doubling delay one address makes guesses at t = 0, 0.2, 0.6, 1.4, 3, 6.2, 12.6, 25.4, 51 s and then one
per 30 s: 17 guesses in a 5 minute ticket lifetime, a success chance of 3 x 17 / 2.56e10 = 2.0e-9 per ticket (even at the owner's
generous bound of 2 guesses per second per peer it would be 3 x 600 / 2.56e10 = 7.0e-8). The hub PC (loopback, 4 guesses per
second at most) is 3 x 1200 / 2.56e10 = 1.4e-7. The cost for multi-address attackers: 17 guesses per address, so 254 aliases (a
whole LAN /24) is 4.3e3 guesses = 5.1e-7 per ticket, and only an attacker with thousands of distinct source addresses on the
owner's private network or tailnet (about 5,100 to reach the ~290 redeems/s server throughput measured in the audit, i.e. 8.7e4
guesses = 1.0e-5 per ticket) gets near the old ceiling; reaching 50% needs about 4e9 guesses per ticket lifetime in every case.
Pairing also needs the human to confirm six words on the new device. The owner's authenticated approvals are never counted against anyone
else's failures (their own unknown-code typos are limited per owner address). Codes are compared in constant time against
the open tickets; at most 3 tickets are open at once.
Public `/oauth/*` POST endpoints refuse a foreign browser `Origin` (403) and a `Host` that is not this hub (421, DNS
rebinding): an IP literal, loopback, this machine's name and fully qualified domain name, `*.ts.net`, `IRIS_PUBLIC_ORIGIN`/`IRIS_PUBLIC_URL`, or a name in
`IRIS_ALLOWED_HOSTS` (comma separated); native clients send no Origin. The 421 body carries `code: "host_not_allowed"` and the
refused host; both clients and Settings > Access show "the hub doesn't recognise the address X; add it to IRIS_ALLOWED_HOSTS or
use <hub IP / Tailscale name>" and keep the credential, which works again as soon as the name is added (SA2-03).
uvicorn runs with `proxy_headers=False`: `X-Forwarded-For` never changes the peer address the limiters key on (SA2-06). The
unauthenticated `/api/hub-identity` display name defaults to `IRIS hub`, not the computer name (set `hub_display_name` to
change it; SA2-07). A device request for `admin` scope needs the owner to
type `ADMIN` (page, Command Center card or REST `confirm_admin`), and is rate limited per peer.

**Safety words are not optional.** Both clients (Python and Electron) accept a hub only when its `/api/hub-identity`
answer carries `sig2` over `sas=1` AND `sas == 1` (shared decision vectors `tests/data/identity_decision_cases.json`, run by
`tests/test_fix_auth.py` and `clients/laptop/test/identity_decision.test.mjs`). A hub that omits or zeroes `sas`, or only signs
v1, is refused with an update message; the four public words are never offered for pairing. A pasted `iris://pair` link must
be confirmed by the owner (hub name, address, key fingerprint) before the code is sent, and a link naming a host outside this
PC / Tailscale with a pinned key is refused.

**Secrets on the client.** No owner token is written to `config.json` (it is roaming). The hub PC's own app signs in with the
loopback local-owner grant; other devices pair with a code. An existing clear `hub_token` in `config.json` is deleted once at
start (one notice; a remote device must pair again). The pasted-token / pairing-file onboarding path is retired. An e2e run
(`IRIS_E2E=1`) must set `IRIS_CONFIG_DIR` and `IRIS_HOME` to temp dirs and the app refuses to start otherwise; the in-tree
`clients/laptop/config.json` is only migrated into the real config with `--migrate-legacy-config`.

**Hub identity (signing key).** The hub holds an Ed25519 key (`hub_signing.key`, owner-only, next to `local_owner.key`; the
public half is `hub_signing.pub`). Its fingerprint (SHA-256 of the public key, `A1B2-C3D4-E5F6`) is shown in the Pair a
device window and carried in the QR (`k=`). `GET /api/hub-identity` signs `nonce | dialed host | channel`; the client
verifies the signature, pins the PUBLIC key, and refuses a mismatch BEFORE it sends the code. A typed address shows the
fingerprint and needs an explicit yes first. If the hub cannot be verified, no code is sent. A signature cannot stop a
relay: on plaintext transports the rule that only loopback, Tailscale and `*.ts.net` are accepted (shared fixture
`tests/data/hub_host_cases.json`, run by both the Python and JS clients) is what prevents an on-path relay of the first
contact. The shared-token HMAC proof still serves already-paired legacy clients, but only when `IRIS_TOKEN` is random (`auth.token_weakness`: a patterned or human-chosen token is answered with a decoy key so the public response cannot be dictionary-attacked offline; the hub logs a warning at start). A paired client re-verifies the pinned key on every connection (at most once a minute) and refuses with HUB KEY CHANGED if it differs, keeping its credential. Re-pairing against a different key needs a typed `RE-PIN`, never a bare yes. `python -m hub keys rotate [--yes] [--revoke-all]` rotates the key and prints what happens to paired devices (restart the hub; they refuse until re-paired). The Electron app also checks the hub against
`hub_signing.pub` before it sends the local-owner secret. The one-time browser link (10 minutes, single use) is printed
only to an interactive console, otherwise written to an owner-only `local_owner_link.txt` that is deleted on use; the
browser session is a random server-side token (cookie `iris_local_owner_<port>`). Rotating `local_owner.key` ends every
local session and socket. The desktop app gets ONE local grant per platform ("This computer (Command Center)").

## Threat model

Assets: the ability to run commands on your devices (via the agent), read memory and conversations.
Attackers considered: another machine on the tailnet/LAN, a malicious web page in your browser, a thief of one device,
someone who reads a log or a backup.

| Threat | Defence |
| --- | --- |
| One leaked/lost device exposes everything (shared token) | Each device has its own grant; revoke it alone. Socket closes immediately |
| Token in config files, logs, backups | OAuth devices hold only a refresh token in the OS credential store (Electron `safeStorage`, `keyring`) or a 0600 file. The hub stores SHA-256 hashes only; nothing secret is logged or returned beyond the intended response |
| Stolen refresh token | Rotation with reuse detection: replaying a rotated token revokes the whole grant (and closes its sockets); a reused device code also revokes the grant it produced |
| Stolen access token | Expires in 15 minutes; revocation is checked in the DB on every request and re-checked on live sockets |
| A web page or proxy abusing the local-owner shortcut | Needs a loopback peer, a loopback `Host`, no forwarding/Tailscale headers and no foreign `Origin`/cross-site fetch metadata; `IRIS_LOCAL_OWNER=off` disables it |
| Guessing codes | Device code = 256-bit random. User code = 8 chars from 20 consonants (~2.6e10) valid 10 min, single use, entering one requires owner auth; wrong lookups are tarpitted per IP and capped per owner address (10 per 10 min); at most 5 pending requests per IP (2 for admin scope, 3 admin requests per 10 min) |
| Rogue device spamming approval cards | 6 `device_authorization` calls/min/IP, pending caps above; the card only works if the owner approves |
| CSRF / clickjacking on the approval page | HttpOnly `SameSite=Strict` cookie scoped to `/oauth`, per-session CSRF token (HMAC), Origin must equal Host, CSP `frame-ancestors 'none'`, `X-Frame-Options: DENY`, no JavaScript |
| Forged tokens | HMAC-SHA256 with a per-purpose key derived from the hub secret; `hmac.compare_digest`; purposes (access / session / csrf) cannot be swapped |
| Browser session outliving its credential | The cookie is bound to the grant (or `IRIS_TOKEN` fingerprint) that minted it and re-checked on every request; 15-minute TTL; rotating the hub secret ends all sessions |
| Agent token used as a UI token | Scopes: `agent` (only `/ws/agent`), `client` (`/ws`, `/api/*`), `admin` (also grants and approvals). Wrong scope: HTTP 403 / WebSocket close 4403 |

Not defended: an attacker with code execution as you on the hub machine (they can read the secret file and the DB), a
compromised owner session at the moment you approve a device, TLS (use Tailscale/WireGuard; the hub speaks plain HTTP).

## Flow (RFC 8628)

```mermaid
sequenceDiagram
    participant D as New device (app / agent)
    participant H as Hub
    participant O as Owner (Command Center or /oauth/device)
    D->>H: POST /oauth/device_authorization {client_id, scope, device_name}
    H-->>D: device_code, user_code BCDF-GHJK, verification_uri, expires_in 600, interval 5
    H-->>O: card "New device wants access: <name> BCDF-GHJK" (WS topic "oauth")
    D->>D: print "Go to <url> and enter code BCDF-GHJK" (app: pairing banner)
    loop every 5 s
        D->>H: POST /oauth/token grant_type=device_code
        H-->>D: authorization_pending | slow_down (interval += 5)
    end
    O->>H: POST /api/oauth/approve {user_code}  (or the page's Approve button)
    D->>H: POST /oauth/token (device_code)
    H-->>D: access_token (15 min), refresh_token (30 d), grant_id
    D->>H: WS /ws  first frame {"type":"auth","token":<access>}
    Note over D,H: every ~13 min: POST /oauth/token grant_type=refresh_token (rotates), then in-band {"type":"auth","token":<new access>} on the open socket
    O->>H: DELETE /api/oauth/grants/{id}
    H--xD: socket closed 4401, access and refresh tokens dead
```

Errors follow RFC 8628: `authorization_pending`, `slow_down`, `expired_token`, `access_denied`, `invalid_grant`.
Client ids: `iris-client` (scopes `client`, `admin`) and `iris-agent` (scope `agent`).

### Endpoints

| Endpoint | Auth | Notes |
| --- | --- | --- |
| `POST /oauth/device_authorization` | none | form or JSON; rate limited |
| `POST /oauth/token` | the code/token itself | `device_code` and `refresh_token` grants; bad credentials are tarpitted |
| `POST /oauth/revoke` | the token itself | RFC 7009; always 200 |
| `GET /oauth/device` | owner (cookie or Bearer) | approval page; `?user_code=` prefills |
| `POST /oauth/device/login` | `IRIS_TOKEN` or an admin access token | sets the owner cookie |
| `GET /api/oauth/me`, `/pending`, `/grants` | client / admin | grants shows `current` and `live` |
| `POST /api/oauth/approve`, `/deny` `{user_code}` | admin | what the Command Center card calls |
| `DELETE /api/oauth/grants/{id}` | admin | revokes and closes the grant's sockets |
| WS `subscribe` topic `oauth`, frame `oauth_decision` | admin | cards without REST polling |
| `GET /api/setup/checklist`, `POST /api/setup/*` | admin | admin only on purpose: the doctor checks list hub-machine paths, ports, network addresses and credential status. A paired `client` device gets 403; use the hub machine's Control Center or an admin device |

### Live sockets

An access token is checked when the socket opens, before every inbound message, and every 30 s. A revoked grant, an
expired token or a rotated hub secret closes the socket with 4401. A socket survives token expiry only if the client
sends a fresh token for the same grant in-band (`{"type":"auth","token":...}`); all bundled clients do this.

## Where things live

| Thing | Location |
| --- | --- |
| Users, grants, refresh-token hashes, device codes | SQLite tables `oauth_*` in `hub/iris.db` (versioned migrations in `hub/oauth/store.py`) |
| Hub signing secret | `hub/iris.db.oauth_secret` (0600; on Windows the ACL is reduced to your account). Never commit (gitignored) |
| Owner | created implicitly the first time the legacy token is used as the bootstrap credential; one owner today, every grant carries a `user_id` so members can be added |
| Client refresh token | Electron: `safeStorage`-encrypted file in the app's userData. Python: OS keyring if installed, else `~/.iris/oauth-*.json` (0600) |

## Migration (your existing setup)

Nothing breaks: `hybrid` is the default and the shared token keeps working everywhere.

1. Update and restart the hub. Run `python -m hub doctor` (new lines: Auth mode, Paired devices, OAuth secret).
2. Pair each device, one at a time:
   - new/remote machine: `python scripts/setup.py --client-only --oauth --hub-url ws://<hub-ip>:7865/ws`
     (also the default when you pass `--client-only --hub-url` without a token). It prints the code.
   - existing install: set `"auth": "oauth"` and empty `hub_token` in `clients/laptop/config.json`, then start the app
     (the app shows the code) and run `python clients/laptop/agent.py --oauth` once for the agent, `python clients/laptop/main.py --oauth` for the CLI/voice client.
   - `python scripts/pair.py --oauth` prints these steps with this hub's address and sends no token.
3. Approve each in Command Center -> Settings -> Devices & access (a card appears at the top), or open
   `http://<hub>:7865/oauth/device`, sign in with `IRIS_TOKEN`, enter the code.
4. Check Settings -> Devices & access lists everything, then go oauth_only.

## Going oauth_only

Set `IRIS_AUTH_MODE=oauth_only` in `hub/.env` and restart. Then `IRIS_TOKEN` is accepted only:

- from loopback peers (the hub machine itself, Host header checked), and
- by the owner endpoints (`/oauth/device*`, `/api/oauth/*`) from anywhere, so you can still approve devices and recover.

Everything else (remote `/ws`, `/ws/agent`, `/api/*`) needs an OAuth access token. `IRIS_TOKEN` must stay set (it is the
bootstrap credential; the hub still refuses tokens shorter than 32 characters). `python -m hub doctor` warns while
legacy is still enabled on a hub that listens beyond loopback or has grants.

## Recovery

All of these work with the hub stopped, from a shell on the hub machine:

```bash
python -m hub auth status                 # mode, owner, grant count, secret present (never prints secrets)
python -m hub auth list [--all]
python -m hub auth revoke <id-prefix|all>
python -m hub auth rotate-secret          # invalidates every access token and owner session; refresh tokens survive
python -m hub auth reset-owner [--yes]    # revoke every grant + rotate the secret; recreate the owner
```

Locked out (lost the only admin device)? On the hub machine, `IRIS_TOKEN` from `hub/.env` still signs you into the
approval page and `/api/oauth/*` (even in oauth_only), and still works over loopback. If you lost that too, edit
`hub/.env` (you own the machine), set a new `IRIS_TOKEN` (`python scripts/setup.py --force`), run
`python -m hub auth reset-owner --yes`, restart, and re-pair devices.

Suspect a leak: revoke that grant in Settings (or `auth revoke`), and if the hub secret may be exposed run `auth rotate-secret`.

## Logging

`oauth.device_request`, `oauth.device_decision`, `oauth.grant_created`, `oauth.grant_revoked`, `oauth.refresh_reuse`,
`oauth.device_code_reuse` and `auth.fail` (peer and reason only) go to `hub.log`. Credentials, codes and cookies never do.

## Known limits

- A refresh response lost in transit makes the retry look like reuse and revokes the grant: the device simply re-pairs. The
  bundled clients persist the new token before using it and serialize refreshes to avoid self-inflicted reuse.
- Access tokens are bearer tokens over plain HTTP; run the hub only on loopback or a private network (Tailscale).
- Dev mode (no `IRIS_TOKEN`) is loopback-only and cannot approve remote devices.

## Owner-quote exemption from the taint gate (QA-LIVE-02)

After a web or connector tool ran, strict taint asks about everything that is not read-only, so "remember that X" typed by the
owner right after a weather question raised a card. A call is now waived from the TAINT gate (only) when every character it can
carry out is the owner's own latest typed message, verbatim (`hub/agent/ownerquote.py`):

- `memory_write`: `content` is the owner's WHOLE sentence of that message (optionally minus a leading "remember (that)" / "save this:"
  command; never a cut out of a sentence), the tags are verbatim in it. Compared and stored after one normalisation (Unicode
  spaces such as NBSP/U+2028 become one space, runs collapse, outer quotes and trailing `.!?` dropped; case, wording and order
  must match; 4 to 300 characters; no control, format or private-use characters). Not exempt when the message contains a
  question or conditional ("?", "is it true", "if", "what if", "should I", "do you think"...), looks like a paste (several URLs,
  3+ lines, code fences, quoted/forwarded/header blocks) or has more than 80 characters outside the quote;
  only `tier` (enum) and `importance` (0..1) may accompany it. A paraphrase, a third-person rewrite or a quote with one extra word
  still asks. The write is also kept out of the quarantine (taint would otherwise hold it for review) only when the same verified
  content is being dispatched.
- `web_fetch` / `http_request`: the message (< 300 chars) holds exactly one URL token and the `url` IS that token (scheme, host, port,
  path, query exactly; no fragment, userinfo, trailing-dot, punycode or non-ASCII host; a prefix never passes); only `max_chars` or a
  GET/HEAD `method` may accompany it.
- It applies only to an attended, user-initiated, typed, non-autonomous task (the message is set by `hub/brain.py` from the
  websocket text itself, empty for voice), for messages up to 300 characters, at most 3 exempt calls per task, and never in dev mode (no `IRIS_TOKEN`: any local process could type as the owner). Every other rule
  (guard rules, host rules, risk class, the autonomy gate) still applies to the call.
- Why this is safe: the taint gate exists because injected text can steer a call's arguments. If every character of the arguments
  is text the owner typed in this turn, injected content has no way into them, so the card adds nothing. Stored memory is exactly
  what the owner typed, and a fetched URL is exactly one the owner typed (no model-built host, path or query). What is NOT covered
  is the owner pasting a SHORT hostile one-liner themselves and tagging it "remember that ..." (paste-shaped messages, 300 chars and the whole-sentence rule exclude longer pastes) and a
  client that falsely labels a spoken turn as typed.
- An approval card nobody answers is left alone after 90 s (unchanged: a human needs time to read the exact details) and the reply is "I didn't get an answer, so I left that alone."
  The card pill for a memory write reads "Saves to memory" and for a web read "Outbound request" (display only; `risk` and `reason`
  are unchanged).
