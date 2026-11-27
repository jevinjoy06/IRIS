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
- **Actions.** Risky tools (shell, file changes, sending mail, app control) require an explicit approval card, and a
  kill switch exists. Approvals are the main safety boundary, so read the card before accepting.
- **Secrets.** Tokens and OAuth secrets live in local files that are git-ignored (`hub/.env`, `config.json`). Logs are
  redacted. Never commit these.
- **Out of scope.** Physical access to your machine, a compromised OS account, malicious Ollama models you install, and
  attacks that need an already-approved action.

IRIS has had internal security reviews but no independent audit. Run it at your own risk.
