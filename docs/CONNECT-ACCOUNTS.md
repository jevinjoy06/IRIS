# Connect your accounts

Every connection is optional. IRIS works without any of them. Connect only what you want.

Before you start, read the short list of what leaves your PC in [What leaves your machine](#what-leaves-your-machine) below.

## The Connections screen

Open the Command Center (Ctrl+Space) and choose **Connections** in the sidebar. Each service has a card that shows:

- its status: Connected, Needs reconnect, Not connected, Disabled, or Blocked by local-only mode
- **Where your data goes**, in plain words
- **What IRIS can do here**, with a Read switch and a Write switch for each area, and a **Read-only** master switch that turns all writes off
- Connect, Reconnect, Disconnect, Test connection and an Enable switch
- **Tools and when they ask**. You can make a tool stricter here but not looser.
- Recent activity

When you connect a cloud service, IRIS first shows what data will be sent and asks you to acknowledge it.

Rules that hold for every connector:

- Anything IRIS reads from a service is treated as untrusted text. It is never followed as an instruction.
- Reads are free. Changes always show a card with the full details first, and you approve each one.
- Start with read access. Add write access later when you want it. You approve each new permission with the provider.

## Google (Calendar, Tasks, Gmail, Drive, Docs)

Takes about 15 minutes the first time. You make your own Google app, so no one else holds your access.

1. Go to console.cloud.google.com. Open the project menu at the top and choose **New project**. Name it `IRIS`.
2. Open **APIs & Services > Library**. Enable the Google Calendar, Tasks, Gmail, Drive and Docs APIs. Enable only the ones you will use.
3. Open **APIs & Services > OAuth consent screen** (named **Google Auth platform** in the newer console). Choose user type **External**, set the app name to `IRIS`, and use your own email for the contact fields. Under **Test users**, add your own Google account. Do not add scopes here.
4. Open **Credentials > Create credentials > OAuth client ID**. Choose application type **Desktop app**. Download the JSON file.
5. Save it as `hub/google/client_secret.json` (or in the folder named by `IRIS_GOOGLE_DIR`). Never commit or share it.
6. From the IRIS folder run:

```bash
python scripts/google_connect_smoke.py --connect
```

Your browser opens. Pick your account and approve the read-only permissions. The script prints PASS or FAIL for calendar, tasks, mail and Drive, with counts only and no message or file contents. The shorter `python scripts/google_auth.py` does the same thing.

If the browser is on a different device from the hub, add `--paste`. Open the printed address and approve. The browser then lands on a page that "cannot be reached" at `http://127.0.0.1:...`. That is expected. Copy the full address from the address bar and paste it into the terminal.

7. To allow changes, add the permissions you want. You approve each one at Google:

```bash
python scripts/google_connect_smoke.py --enable calendar_write tasks_write gmail_draft
python scripts/google_connect_smoke.py --enable gmail_send      # only if you want IRIS to send mail
```

The capability names are `calendar_read calendar_write tasks_read tasks_write gmail_read gmail_draft gmail_send gmail_modify drive_read drive_write docs_write`. IRIS offers a tool to the model only when its permission is granted.

8. Optional safe test of the write path. It creates and then deletes one calendar event and one draft, both labelled `[IRIS TEST - safe to delete]`. It never sends mail:

```bash
python scripts/google_connect_smoke.py --write-test
```

9. In Google Calendar, open Settings, Event settings, and set **Add invitations to my calendar** to **Only if the sender is known**. Otherwise anyone can put text on your calendar.

### Things to know about Google

- **Testing mode expires.** An app left in Testing mode loses its sign-in every 7 days. IRIS shows a card on day 6, and "Google needs you to sign in again" when it expires. Run the `--connect` command again. It takes about 20 seconds and needs no hub restart.
- **Publishing as unverified.** You can publish the app without Google verification so tokens stop expiring weekly. Google then shows an "unverified app" warning on first sign-in. Click Advanced, then Go to IRIS. Check Google's current rules first. If you do this, set `"publishing": "production"` in `hub/google/connection.json` to silence the day-6 warning.
- **Work or school accounts** may block third-party apps. Use a personal account or ask your admin.
- **Honest limit on Gmail permissions.** Google has no draft-only Gmail permission. The permission for drafts (`gmail.compose`) and the one for archive and star (`gmail.modify`) can also send mail. IRIS's own code for these has no send path, but the sign-in itself could send. If that is not acceptable, use read-only Gmail and do not enable `gmail_draft`, `gmail_send` or `gmail_modify`.
- **Send limits.** At most 3 recipients, no Bcc, a 64 KB body and 5 sends per day. A reply goes only to people already on the thread. Sharing is to named people only (up to 3), never "anyone with the link". Deleting a whole recurring series, permanent delete, mail filters and forwarding do not exist.
- **Where the sign-in is kept.** The refresh token is in the Windows Credential Manager. It is not a plain file. Access tokens are kept in memory only.

To disconnect: `python scripts/google_connect_smoke.py --disconnect`. This revokes the token at Google and deletes the stored copy. You can also remove IRIS at myaccount.google.com/permissions.

Full guide with the error table: [connectors/google.md](connectors/google.md).

## Microsoft 365 (Outlook, Calendar, To Do, OneDrive)

You sign in with a short code. There is no secret and no redirect address, so it works from any machine.

1. Go to entra.microsoft.com. Open **Identity > Applications > App registrations > New registration**.
2. Name it `IRIS`. For **Supported account types** choose "Accounts in any organizational directory and personal Microsoft accounts". Leave the redirect URI empty. Click **Register**.
3. Copy the **Application (client) ID**.
4. Open **Authentication > Advanced settings** and set **Allow public client flows** to **Yes**. Save. Without this, sign-in fails with error AADSTS7000218.
5. Open **API permissions > Add a permission > Microsoft Graph > Delegated permissions**. Add only what you will use:

| What you want | Permission |
| --- | --- |
| Read mail | `Mail.Read` |
| Drafts, move, flag, delete mail | `Mail.ReadWrite` |
| Send, reply, forward | `Mail.Send` |
| Read calendar | `Calendars.Read` |
| Change calendar | `Calendars.ReadWrite` |
| To Do tasks | `Tasks.ReadWrite` |
| Read OneDrive | `Files.Read` |
| Change OneDrive | `Files.ReadWrite` |
| Always | `User.Read`, `offline_access` |

Do not click "Grant admin consent" unless you are the tenant admin.

6. Give IRIS your client ID. From the IRIS folder:

```bash
python scripts/set_env.py IRIS_MS_CLIENT_ID          # prompts, input is hidden
python scripts/set_env.py IRIS_MS_AUTHORITY=organizations
python scripts/set_env.py --show                     # confirm; secrets are masked
```

The authority is `common` by default (any account type). Use `organizations` for a work or school mailbox, `consumers` for a personal one, or a tenant domain such as `myuni.edu`. Restart the hub after changing it.

7. Test:

```bash
python scripts/microsoft_connect_smoke.py             # read-only
python scripts/microsoft_connect_smoke.py --write-test
```

It prints a code and a web address. Open the address (microsoft.com/devicelogin), type the code and approve. The `--write-test` run asks you to type `yes`, then creates and deletes one draft and one calendar event labelled `[IRIS TEST - safe to delete]`. Nothing is ever sent.

8. Connect from IRIS: open **Connections**, choose Microsoft, then **Connect**. It shows the code. Start with read access.

### Things to know about Microsoft

- A university or work account may block you from approving apps. Messages like "Need admin approval" (AADSTS90094, 65001, 90095) or "blocked by policy" (AADSTS53003, 53000, 50076) mean the organization's rules stopped you. Connect only the read permissions, use a personal account, or ask IT. A draft message for IT is in [connectors/microsoft.md](connectors/microsoft.md).
- Writes are capped at 30 per hour. Mail bodies are capped at 64 KB. A request too long to fit on the approval card is refused, so you never approve what you cannot see.
- Sharing never makes anonymous links.
- Not included: Teams, SharePoint, file attachments, binary uploads.
- To revoke at Microsoft, remove the app at myapps.microsoft.com (work or school) or account.live.com/consent/Manage (personal).

## GitHub

IRIS uses the `gh` command-line tool. It never sees or stores a GitHub token. `gh` keeps its own login.

1. Install the GitHub CLI from cli.github.com.
2. For read-only status and notifications, run `gh auth login`.
3. To let IRIS write (comments, issues, pull requests), use a fine-grained personal access token limited to the repositories you name, with only Issues and Pull requests read/write. Sign in with `gh auth login --with-token`.
4. Check with `gh auth status`. IRIS shows GitHub as connected when `gh` is installed.

Every write asks first and shows the full text. Merging a pull request and creating a release ask with the strictest card, and a release is a draft by default. IRIS checks your notifications about every two minutes and shows a card for review requests, mentions and failing CI. The first check after setup is silent.

Details: [connectors/github.md](connectors/github.md).

## Calendar and news feeds

IRIS can follow calendar (`.ics`) and RSS or Atom feeds. It can only read them.

1. Get the feed address. In Canvas: Calendar, then **Calendar Feed**. In Google Calendar: Settings, your calendar, Integrate calendar, **Secret address in iCal format**. In Outlook: Settings, Calendar, Shared calendars, **Publish a calendar**. For news, use a site's RSS or Atom link.
2. Tell IRIS: "subscribe to this calendar feed: <link>". Confirm the card. The link must start with `https://` or `webcal://`.

Treat a secret calendar link like a password. IRIS stores it in its encrypted secret store and does not show it again. If it leaks, reset it at the source and subscribe again. You can follow up to 20 feeds. Ask "what is due this week?" or "any news from X?". IRIS warns you when an assignment is due within 48 hours.

CalDAV is supported for read-only use, but today the hub admin adds it from code. A settings form is **planned**.

Details: [connectors/feeds.md](connectors/feeds.md).

## Notes folder (Obsidian or any Markdown folder)

Everything stays on your computer. This connector makes no network calls, so it keeps working in local-only mode.

1. Pick a dedicated folder of `.md` files. Do not pick a drive root or your whole home folder.
2. Set the environment variable `IRIS_NOTES_VAULT` to that folder's path before the hub starts. A settings form on the Connections screen is **planned**; check whether your build offers it.
3. Ask "what did I write about eigenvalues last week?" or "add this to today's note".

IRIS ignores hidden folders (`.obsidian`, `.git`, `.trash`) and only touches `.md` files. Adding to notes asks first, unless the note is inside an "inbox" folder you have allowed. Replacing a whole note always asks and keeps a backup copy in `.iris-backups/`.

Details: [connectors/notes.md](connectors/notes.md).

## City conditions

Public road, weather, campus-alert and bus-schedule information near home. It is off until the owner sets a contact and lists the sources. It is read-only and built for one area. See [connectors/city.md](connectors/city.md).

## Local-only mode

Local-only mode is a switch at the top of the **Connections** screen. You can also start the hub with `IRIS_LOCAL_ONLY=1`.

When it is on, IRIS sends nothing out by itself. A tool runs only if it is classified as local. These stop:

- every cloud connector: Google, Microsoft, GitHub, calendar and news feeds, city conditions
- web search, web fetch, web browse, web screenshots and general HTTP requests
- remote MCP servers (they are not connected)
- calendar, mail and task signals, and the briefings built from them

These keep working: the local models, memory, your files and notes, timers and alarms, system info, the screen description tool, and everything else classified as local.

Two limits:

- Anything not classified is treated as cloud and blocked.
- If you approve a shell command or a Python snippet, that command is your own and can still reach the network. IRIS itself sends nothing for it.

Turning it on opens a confirmation that lists what will stop.

## What leaves your machine

With no accounts connected and no web search key, nothing leaves except downloads of models, Python packages and Tailscale traffic between your own devices.

With connections, this is the data that goes out. The language model itself always runs locally.

| Service | What is sent |
| --- | --- |
| Google | event ids and time ranges, search terms, and on a write, the exact fields you approved |
| Microsoft | the same kind of request to Microsoft Graph, and on a write, what you approved |
| GitHub | the repository name, issue and pull request numbers, and on a write the exact text you approved. Nothing from your memory or conversations |
| Feeds | a GET request to each feed address you subscribed to |
| City conditions | requests to a short fixed list of public hosts (TxDOT, the National Weather Service, Texas A&M) |
| Web search | your search words, to Tavily, only if you set `TAVILY_API_KEY` |
| Web fetch and browse | a request to the page you asked about |

Your conversations, memory, files and notes are not sent to any of these. The full list is in [PRIVACY.md](PRIVACY.md), and the **Privacy** screen shows a live record of every outbound domain.

## Troubleshooting a connection

| You see | Do this |
| --- | --- |
| "Google needs you to sign in again" | Run `python scripts/google_connect_smoke.py --connect` |
| "Access blocked: IRIS has not completed the Google verification process" | Add your account as a test user in step 3 |
| "Google capability 'x' is not enabled" | Run `--enable x` |
| "client_secret.json not found" | Do Google steps 4 and 5 |
| "no IRIS_MS_CLIENT_ID" | Do Microsoft step 6 |
| AADSTS7000218 | Set Allow public client flows to Yes (Microsoft step 4) |
| "needs you to sign in again" (Microsoft) | The sign-in expired or was revoked. Reconnect |
| "Blocked by local-only mode" | Turn local-only mode off on the Connections screen |

More in [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
