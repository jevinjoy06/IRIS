# What's new in IRIS

## 1.0.2

- After updating, restart the hub so the new version is what runs: on the PC that runs it, use Restart hub in the tray menu.
- Shell commands that delete files, shut the PC down or install software now ask first, even when the model calls them harmless.
- The Python sandbox refuses more ways of writing outside its folder. It is not a security boundary.
- Forgetting a fact also removes the copies held for review, and sensitive facts are shown only to the owner's sign-ins.
- Facts about health, religion, politics and similar are recognised as sensitive in installed and downloaded copies too.
- Stopping the hub no longer closes programs IRIS opened for you, and no longer ends an unrelated program.
- A voice sign-in cannot accept a handoff, and losing it no longer falls back to a wider sign-in.
- Backups and database recovery work when the data folder's name contains #, ? or %, and setup removes the downloaded pairing file.
- The Python sandbox now also refuses to change IRIS's own database, settings and key files inside a folder you approved.
- A saved sign-in file is kept unless another secure place really holds the same sign-in.
- On an installed hub, the process, battery, network, volume, media and machine health tools work.
- Approval cards no longer say a web page or file was read when only names were.
- Setting up IRIS on the PC that runs it can finish: the health check, the device and "About you" steps and the pairing code work, and Node.js is no longer asked for.
- When IRIS asks you a question during a task, only the device that started it, your own devices or your voice can answer.
- File names, window titles and other text someone else may have written now count as outside text, so IRIS asks before acting on risky requests that follow them.
- An installer or hub bundle built from the source now includes everything the hub needs to start (earlier ones did not), and no longer picks up saved secrets and data from a PC that had run IRIS from source.

## 1.0.0

- Today view: your schedule, deadlines, captures and alarms on one page.
- Quick capture: press Ctrl+Shift+Space anywhere, type a thought, press Enter. Review and undo in Inbox.
- Mail view: Gmail and Outlook together, sorted into urgent, needs a reply, FYI and bulk. Read-only.
- Assignments view: one list of what is due, merged from your calendar feeds, courses and tasks.
- Look at a window: press Ctrl+Shift+L to have IRIS look at the front window once. Password managers and banks are never captured.
- About page: see the app and hub versions, what changed, and roll the hub's settings back to the last good copy.
