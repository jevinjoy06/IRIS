# Security policy

## Reporting a vulnerability

Please do **not** open a public issue for a security problem. Use GitHub's private reporting instead: open the
**Security** tab of this repository and choose **Report a vulnerability**. Include what you found, how to reproduce
it, and which version or commit. You should get an acknowledgement within a week. This is a one-person project, so
fixes are best effort. You will be told when a fix is released and credited if you want.

Please allow a reasonable time for a fix before you publish details.

## Supported versions

Only the latest release and the default branch are supported.

## Threat model (summary)

IRIS is built to run on machines you own. It is not hardened for exposure to the open internet.

- **Network.** The hub accepts clients over WebSocket. It is meant for localhost, your LAN or a private Tailscale
  network. Do not expose the hub port to the internet. Clients authenticate with a token that setup generates; keep it
  secret.
- **Local models.** Conversations are handled by Ollama on your GPU PC. Optional connectors (mail, calendar, GitHub,
  web search) reach the internet only after you connect them, with the scopes you grant.
- **Untrusted content.** Web pages, mail and files are treated as untrusted input to the model. Content read from the
  web or mail cannot, by itself, approve an action.
- **Actions.** Approval cards are the main safety boundary, so read the card before accepting. They do not cover every
  action. In a turn you typed yourself, with no outside text in the conversation:
  - **Asks**, among others: a call that the model labels destructive, outbound or spending; a shell command with no
    label; whatever the model calls it, a shell command that the hub recognises as deleting, discarding git work,
    shutting down or stopping programs, changing disks, the registry, scheduled tasks or accounts, installing or removing
    software, downloading a file or running a download, or one it cannot read; a command or script that matches another
    check (a `>` overwrite, `git push`, uploads, reading secrets, Python that asks for network access or an extra
    writable folder); overwriting or deleting a file with the file tools, moving files outside the scratch folder,
    opening an app that is not on the well-known list; changes to connected accounts; MCP tools you have not marked
    read-only.
  - **Runs without a card:** a shell command the model labels harmless that matches no check. This includes running
    programs and scripts by name (a build or test run may delete or install things) and moving, renaming or overwriting
    files with commands such as `move`, `copy` or `Set-Content`. The shell is not sandboxed. Also free: most Python
    snippets, creating new files, opening well-known apps, fetching public web pages, and saving memories, schedules,
    timers or clipboard text. The checks read the text of the command and can miss a harmful one.
  - **The `run_python` sandbox is not a security boundary.** It refuses ordinary attempts to use the network, start
    programs, write outside its scratch folder or read protected secret files, but it can read other files, and code
    written to get around it can. Treat a Python snippet like any program run under your account.
  - **After outside text** (web pages, files IRIS did not write, mail, calendar, voice input) far fewer calls run free.
    The output of a shell command or script is not itself treated as outside text in a turn you are watching.
  - **Unattended work** has its own rules. With the default settings some low-risk actions run without a card.

  The full rules are in [docs/IRIS-OVERVIEW.md](docs/IRIS-OVERVIEW.md), section 5. A kill switch pauses autonomy,
  proactive features, connectors and the tool forge.
- **Secrets.** Tokens and OAuth secrets live in local files that are git-ignored (`hub/.env`, `config.json`). Logs are
  redacted. Never commit these.
- **Out of scope.** Physical access to your machine, a compromised OS account, malicious Ollama models you install, and
  attacks that need an already-approved action.

IRIS has had internal security reviews but no independent audit. Run it at your own risk.
