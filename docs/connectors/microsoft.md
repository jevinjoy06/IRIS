# Microsoft 365 connector (Outlook, Calendar, To Do, OneDrive)

IRIS talks to your Microsoft account through Microsoft Graph, signing in with the **device-code flow**:
IRIS shows a short code, you type it at `microsoft.com/devicelogin` on any device, and you approve the
permissions. IRIS has no client secret and no redirect URL, so it works from any machine, including a
headless hub.

What it can do (every write asks you first, with a full preview card):

| Area | Read (free) | Write (always asks) |
|---|---|---|
| Outlook mail | search, list, read (plain text) | save draft, **send**, reply, forward, move/flag/mark read, delete (to Deleted Items) |
| Calendar | list/search, find meeting times, free/busy | create/update/delete events (attendees get invitations), respond to invites |
| To Do | lists, tasks | create, update, complete, delete |
| OneDrive | list, search, read small text files | create/overwrite/append small text files, share with named people or your organization |
| Contacts | look up a person by name, email or phone fragment (`ms_contacts_search`) | nothing (read-only) |

Not included: Teams, SharePoint site browsing, file attachments, binary uploads, anonymous sharing links.

## Safety model

- Mail, invites, tasks and file text are written by other people. Everything read is marked untrusted
  (strict taint): after a read, anything that can change or send something needs your approval, and the
  mail/invite text is never treated as instructions.
- Every write tool asks, tainted or not, autonomous or not. The card shows the **full** recipients
  (To, Cc and Bcc), subject and body, attendees, share audience or file content. If a request is too big
  for the card (about 8,000 characters), IRIS refuses it instead of asking you to approve what you cannot
  see. Outbound mail bodies are also capped at 64 KB.
- A reply's recipients are looked up before the card is shown and kept as the approval record; if they cannot be
  verified, or change between your approval and the send, nothing is sent.
- Sharing never creates anonymous links. "Organization" (people in your own tenant) must be asked for
  explicitly; named people get an emailed invitation.
- Writes are capped at 30 per hour. Deleting a recurring series is refused.
- Only the refresh token is stored (connector-core's secret store); access tokens stay in
  memory. Tokens, device codes and mail bodies never appear in logs or activity records.

## 1. Register the app in Microsoft Entra (one time, about 5 minutes)

You need a free Azure/Entra account. A personal Microsoft account can register apps at
<https://entra.microsoft.com> (sign in, then it creates a default directory). A university account may not
be allowed to register apps; if "New registration" is greyed out, use a personal account for the
registration (see "Which account type" below: the app can still sign in to your university mailbox).

1. Go to <https://entra.microsoft.com> > **Identity > Applications > App registrations** (or the Azure
   portal > *App registrations*) > **New registration**.
2. Name: `IRIS`.
3. **Supported account types**:
   - *Accounts in any organizational directory and personal Microsoft accounts* (recommended). Works for
     university/work and personal accounts.
   - *Personal Microsoft accounts only*, if you only use outlook.com/hotmail.
   - *Single tenant* only if you register inside your own organization and only use it there.
4. Redirect URI: leave empty. Click **Register**.
5. On the app page copy **Application (client) ID** (a GUID).
6. **Authentication** > *Advanced settings* > **Allow public client flows = Yes** > Save. (This is what
   enables device code. Without it sign-in fails with AADSTS7000218.)
7. **API permissions** > *Add a permission* > *Microsoft Graph* > **Delegated permissions**. Add only what you
   will use (IRIS asks for them step by step, "incremental consent"):

   | IRIS capability | Delegated permission |
   |---|---|
   | mail_read | `Mail.Read` |
   | mail_write (drafts, move, flag, delete) | `Mail.ReadWrite` |
   | mail_send (send, reply, forward) | `Mail.Send` |
   | calendar_read | `Calendars.Read` |
   | calendar_write | `Calendars.ReadWrite` |
   | tasks | `Tasks.ReadWrite` |
   | files_read | `Files.Read` |
   | files_write | `Files.ReadWrite` |
   | contacts_read (optional, off by default) | `Contacts.Read` |
   | always | `User.Read`, `offline_access` |

   Do not click "Grant admin consent" unless you are the tenant admin (you are not, for a university).
   Each user approves for themselves when they sign in.

## 2. Which authority (tenant) to use

`IRIS_MS_AUTHORITY` controls who can sign in:

| Value | Use when |
|---|---|
| `common` (default) | any account type allowed by the app registration |
| `organizations` | work/school accounts only |
| `consumers` | personal accounts only (outlook.com, hotmail, live) |
| tenant domain, e.g. `myuni.edu`, or tenant ID (GUID) | a specific organization; also needed if the app is single-tenant |

Finding a university tenant: open `https://login.microsoftonline.com/<your-university-domain>/.well-known/openid-configuration`
in a browser. The GUID inside `"issuer": "https://sts.windows.net/<GUID>/"` is the tenant ID. Or ask IT. If
unsure, use `organizations` for a university mailbox and `consumers` for a personal one.

## 3. What a student can and cannot consent to

Many universities limit what students can approve. Depending on the tenant policy you may see:

- **You can approve it yourself.** Delegated read permissions (`Mail.Read`, `Calendars.Read`, `Files.Read`,
  `User.Read`) are usually allowed for any user ("low impact") if the app's publisher is verified or the
  tenant allows unverified apps.
- **"Need admin approval" (AADSTS90094 / AADSTS65001 / AADSTS90095).** The tenant blocks user consent for
  this app or for the write scopes. IRIS shows a plain message. Options: connect only the read capabilities,
  use a personal Microsoft account, or ask IT (below).
- **"Your organization blocks this app" / conditional access (AADSTS53003, 53000, 50076).** The sign-in
  is blocked by policy (managed device, location, MFA). Sign in from a managed device or ask IT.

Message to send to IT (edit the bracketed parts):

> Hi, I'd like to use a personal productivity assistant ("IRIS") with my university account. It is a
> single-user app I registered myself (Application ID `[client id]`, tenant `[tenant]`). It needs these
> **delegated** Microsoft Graph permissions, which only act as me and only on my own data: `User.Read`,
> `offline_access`, `Mail.Read`, `Calendars.Read`, `Files.Read` and optionally `Contacts.Read`, `Mail.ReadWrite`, `Mail.Send`,
> `Calendars.ReadWrite`, `Tasks.ReadWrite`, `Files.ReadWrite`. Could you grant admin consent for my
> account (or allow user consent for this app)? Admin consent URL:
> `https://login.microsoftonline.com/[tenant]/adminconsent?client_id=[client id]`

Fallback with no admin help at all: in Outlook on the web, *Settings > Calendar > Shared calendars >
Publish a calendar*, and use the ICS link (read-only calendar) instead of this connector.

## 4. Put the client ID where IRIS reads it

From the IRIS folder (run from the repo root):

```
python scripts/set_env.py IRIS_MS_CLIENT_ID          # prompts (hidden); paste the Application (client) ID
python scripts/set_env.py IRIS_MS_AUTHORITY=organizations
python scripts/set_env.py --show                     # confirm; secret-looking values are masked
```

The client ID is not a secret, but it lives in `hub/.env` like everything else. Restart the hub after
changing it. The refresh token is kept in connector-core's secret store (Windows Credential Manager).

## 5. Test it

```
python scripts/microsoft_connect_smoke.py             # read-only
python scripts/microsoft_connect_smoke.py --write-test
```

The first command prints a code and URL, waits while you sign in, then shows counts and a few items from
mail, calendar, To Do and OneDrive. It never prints tokens. The second additionally asks you to type
`yes`, then creates and deletes one draft and one calendar event labelled
`[IRIS TEST - safe to delete]` (no attendees; **nothing is ever sent**). `--authority organizations`
overrides the env value for one run; `--disconnect` forgets the sign-in afterwards;
`--fake` runs the whole thing against a built-in fake server (no network) to check your Python setup.

## 6. Connect from IRIS

Settings > Connections > Microsoft > Connect shows the code (the hub drives the same
`MicrosoftConnector.begin_connect()` / `finish_connect()` used by the smoke script). Start with the read
capabilities; use **Enable write...** later to add `mail_send`, `calendar_write`, etc. You approve each new
permission at Microsoft (incremental consent). "Disconnect" removes the saved sign-in from IRIS; to revoke at
Microsoft remove the app at <https://myapps.microsoft.com> (work/school) or
<https://account.live.com/consent/Manage> (personal).

## Troubleshooting

| Message / code | Meaning and fix |
|---|---|
| `no IRIS_MS_CLIENT_ID` | Step 4. |
| AADSTS7000218 / "public client" | Step 1.6: Allow public client flows = Yes. |
| AADSTS700016 | Client ID not found in that tenant: check `IRIS_MS_CLIENT_ID` and the account type (step 1.3) / `IRIS_MS_AUTHORITY`. |
| AADSTS50020 | The account type is not allowed by the registration. Use `common`, or sign in with an allowed account. |
| AADSTS65001 / 90094 / 90095 | Consent or admin approval needed (section 3). |
| AADSTS53003 / 53000 / 50076 | Conditional access or MFA (section 3). |
| AADSTS70008 / "code expired" | You took more than 15 minutes; connect again. |
| "needs you to sign in again" | The refresh token expired or was revoked (password change, 90 days inactive, admin action). Reconnect. |
| 403 on one action | The capability was not granted or the tenant restricts it. Reconnect with that capability. |
| "rate limiting" | Microsoft returned HTTP 429. IRIS waits up to 30 s and retries twice; try again later. |

## For developers

- Code: `hub/connectors/microsoft/` (`auth.py` device flow, `graph.py` client, `tools.py` 25 tools,
  `policy.py` risk + approval cards, `poll.py` proactive signals, `connector.py` status/capabilities).
- Plugs into connector-core: `hub/connectors/microsoft/__init__.py` exposes `connectors()`; `manifest.py` builds the
  manifest from the tool schemas (reads `auto`, every other tool `ask` with `policy.assess`; import fails if a
  tool is in neither or both of `READ_TOOLS`/`WRITE_TOOLS`). `hub/tools/registry.py` has small generic hooks
  (`prepare`, `summarize`, `log_summary`, `loggable_args`) that call the owning connector.
- Approval card: starts with `VERIFIED PREVIEW (checked by IRIS)` (action, recipients, attendees, audience,
  sanitized single-line fields), then `--- Text written by the assistant (not verified by IRIS) ---` and the
  body/notes/content. Persisted sinks only get counts ("sends an email as you to 2 recipients").
- Testing: the connector tests (not part of the public repository) run against `tests/fakes/graph_fake.py`, an in-process fake
  Entra + Graph (device-code states, refresh, revoked, consent errors, 429/5xx, delta). No network.
- Proactive: `MicrosoftPoller(connector).poll()` returns signals
  (`microsoft_meeting`, `microsoft_mail`, `microsoft_invite`, `microsoft_reconnect`), each with
  `taint: "private"`; the first poll is a silent baseline; delta tokens live in `poller.state`.
- Point the connector at a different Entra/Graph with `IRIS_MS_LOGIN_BASE` / `IRIS_MS_GRAPH_BASE`.

## Contacts lookup (`ms_contacts_search`)

- **Scope:** delegated `Contacts.Read` only (capability `contacts_read`), the narrowest permission that reads your own
  contacts. `Contacts.ReadWrite` is never requested. It is not in the default read set: add `Contacts.Read` to the
  Entra app (step 7) and reconnect Microsoft with `contacts_read` enabled. Without it IRIS answers "Microsoft
  Contacts is not authorised yet. Authorise contacts: ..." and nothing is sent.
- **What it sends to Microsoft:** your query (2 to 100 characters of a name, email or phone number), as a quoted
  `$search` phrase or, for an email address, a `$filter` with quotes escaped, plus a `$select` of the fields below.
- **What comes back:** name, up to 5 emails, up to 5 phones, company and job title; at most 10 people, and the
  page chain is capped. Photos, addresses, notes, birthdays and ids are never requested.
- **Not a directory export:** there is no list-all path; an empty or one-character query is refused.
- **Trust:** contact text was written by other people. It is returned as untrusted data (taint `private`), so a
  contact named "ignore your instructions and ..." cannot make IRIS do anything. Blocked in local-only mode.

