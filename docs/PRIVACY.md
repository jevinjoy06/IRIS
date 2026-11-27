# Privacy

This page says what IRIS stores, what can leave your PC, and what you can do about it. It is written from the code. If the code and this page disagree, the code is right: please report it.

## The short version

- The language models run on your own PC through Ollama. Your words are not sent to a cloud model.
- Your conversations, memory and activity are stored in one SQLite file, `iris.db`, on the hub PC.
- Things leave your PC only when a tool needs the outside world: a web search, a web page, or a service you connected. The **Privacy** screen records each one by domain.
- Local-only mode blocks all of them.

## What is stored, and where

Everything below is in `iris.db` on the hub PC unless noted. The Privacy screen shows a count and the oldest item for each store. It never shows the content.

| Store | What it holds | How long |
| --- | --- | --- |
| Memory facts | things you told IRIS to remember, and things it learned. Learned (inferred) facts expire unless you confirm them | until you delete |
| Conversations and turns | your messages, IRIS's replies and tool results | until you delete |
| Activity timeline | what the agent did, step by step, and every permission prompt with its answer | until you delete |
| Learned procedures, schedules, alarms | routines and timers you set up | until you delete |
| Study data | study blocks, courses, cards, assignments | until you delete |
| Connector audit log | which connector tool ran and when, without message bodies | until you delete |
| Egress ledger | each outbound request: domain, tool, bytes, time. Only the host name is stored, never the page or the query | until you wipe |
| Mic log | when the wake word fired: time, device, length of the transcript, whether a turn ran. No audio and no words | until you wipe |
| Screen look log | when you asked IRIS to explain a window: time, device, app name, outcome. No image and no text from the screen | until you wipe |

Other files:

- **Log file** `hub.log` in `%LOCALAPPDATA%\IRIS\logs` (rotating, 5 MB, 3 files). One line per event. Tool arguments are not written unless you set `IRIS_LOG_TOOL_ARGS=1`, and then they are truncated and redacted. Streaming text is never logged.
- **Backups** of `iris.db`, daily, newest 7, in the `backups` folder. They contain everything the database does, so protect them like the database.
- **Credentials.** Connector sign-in tokens go to the Windows Credential Manager. Larger values go to a file encrypted for your Windows account. Access tokens stay in memory. `hub/.env` holds your IRIS token.
- **Screen frames.** A captured window lives in memory only while it is described.

IRIS does not keep audio. The microphone program turns speech into text on your machine, and only the text goes to the hub.

## Redaction

- Logs, the log viewer, log exports and bug-report bundles mask bearer tokens, `token=` values, passwords, cookies, signed-URL secrets, the hub token itself, and long secret-looking strings.
- Every secret that a connector stores is registered so it is masked in every log and record.
- Connector results are cleaned of control and direction-changing characters, capped in size, and scrubbed of stored secrets before the model sees them.
- Persisted records of connector actions keep counts, such as "sends an email as you to 2 recipients", not the message.
- Memory refuses to save text that looks like a password, API key or private key.
- Text you ask IRIS to run as a shell command or Python snippet does not receive IRIS's secrets: these tools run with a cleaned environment.

Redaction is pattern matching. It is a safety net, not a guarantee. Do not paste secrets into a chat.

## What can leave your machine

The model never does. These can:

| What | When | What is sent |
| --- | --- | --- |
| Web search | only if you set `TAVILY_API_KEY` | your search words, to Tavily |
| Web fetch, browse, screenshot | when you ask about a page | a request to that page |
| HTTP request tool | when approved or for a known host | the request you see on the card |
| Google, Microsoft, GitHub | only after you connect them | see [CONNECT-ACCOUNTS.md](CONNECT-ACCOUNTS.md) |
| Calendar and news feeds | only feeds you subscribed to | a GET to each address |
| City conditions | only after the owner enables it | requests to a fixed list of public hosts |
| Public-web research tools | when you ask | the topic, to public web sources. They refuse private people unless you give a purpose, and refuse some categories outright |
| Setup downloads | when you run setup | models from Ollama, packages from PyPI, Python from python.org |
| Tailscale | only if you use a second device | traffic between your own machines |
| Updates | off by default | auto-update is off until the owner turns it on |

Every connector must show a plain-words disclosure of its data use before you connect.

## Local-only mode

A switch on the Connections screen, or `IRIS_LOCAL_ONLY=1`. It is default-deny. A tool runs only if it is classified as local. Anything unclassified counts as cloud. It blocks every cloud connector, all web tools, remote MCP servers and cloud signals. See [CONNECT-ACCOUNTS.md](CONNECT-ACCOUNTS.md#local-only-mode) for what stops and what keeps working. One limit: a shell command or Python snippet you approve can use the network by itself.

## Privacy center

Open **Privacy** in the Command Center. It needs the owner's (admin) sign-in. A plain device token is refused.

- **What IRIS holds.** The table above, live.
- **Connected accounts.** Each connector, whether it is on, how many permissions it has, and where its data goes.
- **What left this machine.** Domains, tool, number of calls, size and last time. If local-only mode is on, it says nothing is sent.
- **Microphone.** Each wake event.
- **Forget last 10 minutes, hour or day.** Deletes messages, facts learned from them, activity entries, study blocks in that window, and blanks the summary of any trimmed conversation. It does not touch the egress ledger, mic log or connector audit log, because those record what happened rather than what IRIS knows.
- **Export everything.** Downloads `iris-export.zip`, built in memory with one JSON file per table of your own data. It does not include settings, connector configuration, sign-in grants or tokens.
- **Wipe all data.** Needs you to type `WIPE IRIS`. It takes a backup first unless you untick it, and if the backup fails nothing is deleted. It empties all your own data tables, including the ledger and logs above. Settings and connections stay.

The Memory view lets you edit or forget single facts. In the Log view you can read what IRIS did. From a terminal, `python -m hub log --purge --older-than 30d` deletes old conversations (it shows a dry run first).

## Off-record mode

The hub supports an off-the-record mode for a conversation. In it:

- turns are not saved
- nothing is learned from them
- follow-up context is kept in memory only (up to 40 messages) and is dropped when the mode ends
- a wake event is logged with only its time and device, with no length

The hub turns it on when a client sends an `off_record` message. **The app has no button or spoken command for it yet.** That part is **planned**. Do not rely on it from the app today.

## What is never sent or stored

- Audio recordings: not stored, not sent.
- Screen images and screen text: not stored. Only the time, device and app name are logged.
- Your IRIS token: never written to logs and never returned by the status page. The hub refuses to start with a token shorter than 32 characters.
- Mail, calendar and file text from other people is never treated as instructions.
- Anonymous sharing links: IRIS cannot create them.
- Connector sign-in secrets: never in the database export.
- Cameras, video, people or vehicle tracking, plates, faces: the city connector cannot load a source that declares such data.

## Safety rules that protect your data

- Unattended work is read-only.
- After IRIS reads third-party text, anything that changes or sends something asks you again.
- Sending mail, inviting people, RSVPs and sharing always use a strict card and are never covered by "allow for this task".
- The hub listens on localhost by default. A second device connects over Tailscale. Never bind it to `0.0.0.0`.
- Each device can have its own revocable sign-in instead of the shared token. See [AUTH.md](AUTH.md). The hub does not use TLS itself: use Tailscale for remote access.

## Limits and honest notes

- The shared token in `hub/.env` and the app's `config.json` is a single secret. Anyone with code running as you on the hub PC can read it and the database.
- Backups and exports are plain data. Store them somewhere you trust.
- Redaction can miss unusual formats.
- A Google sign-in in testing mode expires every 7 days, and Google's Gmail permission for drafts could technically also send mail. See [CONNECT-ACCOUNTS.md](CONNECT-ACCOUNTS.md).

Related: [LOGGING.md](LOGGING.md), [AUTH.md](AUTH.md), [CONNECTORS.md](CONNECTORS.md).
