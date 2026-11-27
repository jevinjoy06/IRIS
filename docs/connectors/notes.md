# Notes vault connector (Obsidian or any Markdown folder)

IRIS can search and read your notes, follow `[[wikilinks]]` and backlinks, and add to your notes. Everything stays on
your computer: this connector has no network code at all (egress class: local, so it keeps working in local-only mode).

## Choose the vault folder

The vault is the folder that holds your `.md` files (in Obsidian: the folder you opened as a vault). You choose it,
IRIS never does:

- (when the Connections screen offers it) Settings > Connectors > Notes vault, or
- set the environment variable `IRIS_NOTES_VAULT` to the folder path before starting the hub, or
- the hub calls `hub.connectors.notes.vault.set_vault(path, standing_write_folders=["Inbox"], daily_folder="Daily")`.

Pick a dedicated notes folder, not a drive root or your home folder. IRIS ignores hidden folders (`.obsidian`,
`.git`, `.trash`), never follows shortcuts/symlinks/junctions, and only touches `.md` files.

## What it can do

| Tool | Writes? | Asks first? |
|---|---|---|
| `notes_search` (words, `tag`, `days`) | no | no |
| `notes_read` (text, front matter, tags, links, backlinks) | no | no |
| `notes_backlinks` | no | no |
| `notes_append`, `notes_create`, `notes_daily_append` | adds | yes, unless the note is inside an **inbox folder** you allowed |
| `notes_update` (replace a whole note) | overwrites | **always**; a backup copy goes in `.iris-backups/` |

"What did I write about eigenvalues last week?" uses `notes_search` with `days: 7`. "Add this to today's note"
adds `- 09:30 your text` under `Daily/<date>.md`, creating the note if needed.

## Inbox folder with a standing permission

Name one or more folders (for example `Inbox`) as places IRIS may add to without asking each time. It covers adding
and creating inside that folder (and its subfolders) only; replacing a note always asks, and so does anything while
untrusted text (a web page, an email) is in the conversation. With no folders set, every write asks. To let the daily
note be written without asking, add your daily folder to the list too.

## Limits and safety

- Appends up to 20,000 characters, new/replaced notes up to 100,000, at most 60 writes per hour.
- Search indexes up to 5,000 notes; notes over 2 MB are skipped.
- Note text is shown to the model as data, never as instructions; text pasted into your notes cannot make IRIS
  write, run or send anything by itself.
- Paths like `..`, drive letters, `C:\...`, hidden folders, Windows device names and alias spellings are refused.
