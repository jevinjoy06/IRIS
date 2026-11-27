# GitHub connector

IRIS reads GitHub through the `gh` command-line tool (the `github` tool: PRs, issues, CI runs, repo status) and, with
this connector, can also **write** to GitHub and tell you about **notifications**. IRIS never sees or stores a GitHub
token: `gh` keeps its own login.

## Set up (about 2 minutes)

1. Install the GitHub CLI: https://cli.github.com
2. Sign in with the smallest permission you need:
   - Read only (status, notifications): `gh auth login`, choose HTTPS, then a browser or a fine-grained token with
     read access to the repositories you care about plus **Notifications: read**.
   - Writing (comments, issues, PRs): use a **fine-grained personal access token** limited to the specific
     repositories, with only **Issues: read/write**, **Pull requests: read/write**, and (only if you want releases or
     CI re-runs) **Contents: write** / **Actions: write**. Sign in with `gh auth login --with-token`, or later add
     scopes to an existing login with `gh auth refresh -s repo`.
3. Check with `gh auth status`. IRIS shows GitHub as connected when `gh` is installed.

If a write is refused, IRIS says the token lacks permission; widen the token only for that repository.

## What IRIS can do

| Action (`github_write`) | Asks first? | Notes |
|---|---|---|
| pr_comment, issue_comment | always | the full text is on the approval card |
| pr_review (comment / approve / request_changes) | always | an approval needs no text; the others need text |
| issue_create, issue_close, issue_reopen, issue_label | always | labels are validated |
| pr_create | always | card shows title, body, base and head branch |
| pr_merge | always, strictest | never automatic; no `--admin`, no `--auto`, no branch deletion |
| run_rerun | always | re-runs CI (uses Actions minutes) |
| release_create | always, strictest | a **draft** unless you say otherwise |

Rules that always hold:

- The repository must be named as `owner/name`. IRIS never guesses it from a folder.
- Text is limited to 8000 characters. If it is longer IRIS refuses rather than cutting it off, so the card always
  shows exactly what will be posted.
- At most 20 writes per hour.
- `gh api` (arbitrary API calls) is not available to the model at all.
- Text inside issues and pull requests is written by other people. IRIS treats it as untrusted data: it can never
  trigger a write on its own, and while such text is in the conversation every write asks again.

## Notifications

IRIS checks your GitHub notifications about every two minutes and raises a proactive card for review requests,
mentions, assignments, failing CI and security alerts. The first check after setup is silent (it only records what
is already there). No notification text is ever acted on automatically.

## Privacy

Data sent to GitHub: the repository name, issue/PR numbers, and on a write the exact text you approved. Nothing from
your memory or conversations or other connectors. Local-only mode turns this connector off.
