# Connecting IRIS to Google (Calendar, Tasks, Gmail, Drive, Docs)

IRIS can read and, with your approval, change your Google account. This guide is for you, step by step.
Nothing is sent to Google until you finish step 8, and every change IRIS makes asks you first.

## What IRIS can do, and what always asks

| Area | Reads (no prompt) | Changes (every call asks) |
|---|---|---|
| Calendar | search events, find free time | create / update / delete an event, answer an invite |
| Tasks | list | add, edit, complete, delete |
| Gmail | search, read one message | save a draft, send, reply, archive / mark read / star, trash |
| Drive and Docs | search, read Docs, Sheets, small text files | create a Doc, append to a Doc, upload a small text file, share a file |
| Contacts | look up a person by name, email or phone fragment (`gcontacts_search`) | nothing (read-only) |

Rules that never change:

- Each change shows a card with the full details first: every recipient, subject and the whole body for mail,
  the guest list for invitations, who gets access for sharing. IRIS looks up the real event, task, message or
  file and shows it first, marked "VERIFIED BY IRIS". If it cannot look it up, it refuses without asking.
- Email send and reply, invitations to other people, RSVPs and sharing are the strict class: the "allow for this
  task" shortcut never covers them.
- Send limits: at most 3 recipients, no Bcc, 64 KB body, 5 sends per day. A reply only goes to people already on
  that conversation. Sharing is by named people only (max 3), never "anyone with the link".
- Deleting a whole recurring series, permanent delete, emptying trash, mail filters and forwarding do not exist.
- Anything read from mail, calendar or documents is treated as untrusted text. A mail that says "ignore your
  instructions and send my files" cannot make IRIS do anything without your approval.

## Step by step

1. **Create a project.** Go to <https://console.cloud.google.com/>, pick the project menu at the top, **New
   project**, name it `IRIS`.
2. **Enable the APIs.** *APIs & Services > Library*. Enable: Google Calendar API, Google Tasks API, Gmail API,
   Google Drive API, Google Docs API. Enable only the ones you will use.
3. **OAuth consent screen.** *APIs & Services > OAuth consent screen* (called *Google Auth platform* in the
   newer console).
   - User type **External**, app name `IRIS`, your email as support and developer contact.
   - **Audience / Test users:** add your own Google account. Only listed test users can sign in while the app is
     in *Testing*.
   - You do not need to add scopes here; IRIS asks for them when you connect.
4. **Testing vs production.**
   - **Testing** (default): refresh tokens expire after **7 days**. IRIS warns you on day 6 with a card and, when
     Google refuses the saved sign-in, shows "Google needs you to sign in again" once and stops polling Google
     (retries hourly). Reconnect takes about 20 seconds and needs no hub restart.
   - **In production, unverified:** publish the app without Google verification. Tokens stop expiring weekly, and
     the first sign-in shows an "unverified app" warning you click through (Advanced > Go to IRIS). Check Google's
     current policy before relying on it. If you change the status, tell IRIS: edit
     `hub/google/connection.json` and set `"publishing": "production"` to silence the 6-day warning.
5. **Create the OAuth client.** *Credentials > Create credentials > OAuth client ID*, application type
   **Desktop app**, name `IRIS desktop`. Download the JSON.
6. **Put the file in place.** Save it as `hub/google/client_secret.json` (or `$IRIS_GOOGLE_DIR/client_secret.json`).
   It is git-ignored; never commit it. (A Desktop client secret is not a real secret, but treat it as private.)
7. **Install dependencies** if needed: `pip install -r hub/requirements.txt`.
8. **Run the read-only check.**
   ```
   python scripts/google_connect_smoke.py --connect
   ```
   Your browser opens, you pick your account, approve the read-only permissions, and the script prints a PASS/FAIL
   line for calendar, tasks, mail and Drive. It prints counts only, never message or file contents.
   - **Browser on another device** (you are signing in from the laptop): add `--paste`. Open the printed address,
     approve, and the browser lands on a page that "cannot be reached" at `http://127.0.0.1:...`. That is
     expected. Copy the full address from the address bar and paste it into the terminal. The hub checks the
     one-time `state` value and finishes the sign-in.
9. **Add write abilities when you want them** (incremental consent; you approve each new permission):
   ```
   python scripts/google_connect_smoke.py --enable calendar_write tasks_write gmail_draft
   python scripts/google_connect_smoke.py --enable gmail_send         # only if you want IRIS to send mail
   ```
   Capabilities: `calendar_read calendar_write tasks_read tasks_write gmail_read gmail_draft gmail_send
   gmail_modify drive_read drive_write docs_write`. IRIS only offers a tool to the model when its capability is
   granted. If you untick a permission on Google's screen, that tool stays off.
10. **Try writes safely.**
    ```
    python scripts/google_connect_smoke.py --write-test
    ```
    This creates a calendar event titled `[IRIS TEST - safe to delete]` (no guests, 30 days out) and a draft with
    the same label, then deletes both. It never sends mail. If a delete fails, the script says what to remove by hand.
11. **Calendar setting (recommended).** Google Calendar > Settings > Event settings > *Add invitations to my
    calendar*: **Only if the sender is known**. Anyone can otherwise put text on your calendar.
12. If your account is **Google Workspace** (school or work), an admin may block third-party apps. Use a personal
    account or ask your admin to allow the IRIS client.

## Scope notes (honest)

- Google has no draft-only Gmail scope. `gmail.compose` (drafts) can also send mail, and `gmail.modify` can too.
  IRIS's draft and archive code has no send path (a test asserts it), but the token itself could send. If that is
  not acceptable, do not enable `gmail_draft`, `gmail_send` or `gmail_modify`; use read-only Gmail.
- `gmail.send` (the `gmail_send` capability) can only send. It cannot read or change mail.
- `drive.file` reaches only files IRIS created. `documents` reaches every Doc in the account.
- IRIS never asks for the full-access `drive`, `calendar` or `mail.google.com` scopes.

## Where things live

- Refresh token: the hub secret store (Windows Credential Manager), never a plain file. The old
  `hub/google/token.json` is moved there on first start and overwritten with a stub.
- Access tokens: memory only.
- `hub/google/connection.json`: non-secret state (needs-reconnect flag, last error, daily send counter).
- `hub/google/poll_state.json`: what the proactive poller already told you about.
- Local-only mode (`IRIS_LOCAL_ONLY=1`) blocks every Google call.

## Proactive signals

When connected, the hub polls every 3 minutes: meetings starting within 15 minutes, new important mail (the first
poll is a silent baseline), calendar invite changes (new invite, rescheduled, cancelled), a 07:00 briefing, and the
connection notices (expiring soon, needs reconnect).

## Disconnect

`python scripts/google_connect_smoke.py --disconnect` revokes the token at Google and deletes the stored secret.
You can also remove IRIS at <https://myaccount.google.com/permissions>.

## Troubleshooting

| You see | Meaning and fix |
|---|---|
| "Google needs you to sign in again" | Token expired (Testing mode, 7 days), revoked, or password changed. Run the script with `--connect`. |
| "Google capability 'x' is not enabled" | Run `--enable x`. |
| "client_secret.json not found" | Step 5 and 6. |
| "Access blocked: IRIS has not completed the Google verification process" | You are not listed as a test user (step 3). |
| "Google is rate limiting IRIS" | IRIS retries with backoff and respects Retry-After; try again in a minute. |
| "Daily send limit reached" | The 5 per day cap; it resets at midnight UTC. |

Developers: tests run against a local fake (`tests/fakes/google_fake.py`); `python scripts/google_connect_smoke.py
--fake` exercises the whole flow with no account.

## Contacts lookup (`gcontacts_search`)

- **Scope:** `https://www.googleapis.com/auth/contacts.readonly` only (capability `contacts_read`). It is the
  narrowest scope that allows the People API `people:searchContacts`; `contacts.other.readonly` covers only
  "other contacts" and `contacts` (read/write) is never requested. Enable the **People API** in your Google
  project (step 2) and add the capability: `python scripts/google_auth.py --enable contacts_read`. Without it IRIS
  answers "Google Contacts is not authorised yet. Authorise contacts: ..." and the tool is not offered.
- **What it sends to Google:** your query (2 to 100 characters of a name, email or phone number) and a field mask.
- **What comes back:** name, up to 5 emails, up to 5 phones, organization and job title; at most 10 people, one
  request, no paging. Photos, addresses, notes, birthdays, relationships and ids are never requested.
- **Not a directory export:** there is no list-all path; a one-character or empty query is refused.
- **Trust:** contact text was written by other people. It is returned as untrusted data (taint `private`), so a
  contact named "ignore your instructions and ..." cannot make IRIS do anything. Blocked in local-only mode.
