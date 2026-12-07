# kobo2md

Export your Kobo highlights and notes to Markdown notes that any editor or
notes app can open.

```sh
kobo2md --output ~/notes/kobo
# ✓ /home/you/notes/kobo/Lorem Ipsum - Dolor sit amet consectetur adipiscing elit.md
# 1 note(s) from 1 book(s) on N000000000001.
```

## Requirements

- Python 3.9 or newer, no packages needed
- Linux, macOS or Windows

## Install

Clone the repo anywhere and link the script into `~/.local/bin` (on your
`PATH` on most Linux distributions and with most shell setups):

```sh
git clone <repository-url> kobo2md
cd kobo2md
mkdir -p ~/.local/bin
ln -sf "$PWD/kobo2md.py" ~/.local/bin/kobo2md
```

`kobo2md` then works from any folder, and from a systemd service as
`%h/.local/bin/kobo2md` (see [Run when the Kobo is connected](#run-when-the-kobo-is-connected)),
wherever the repo lives. Move the repo and re-run the `ln` line.

On Windows, skip the link and run `py path\to\kobo2md.py`.

## Usage

Connect your Kobo (or several) and run:

```sh
kobo2md --output ~/notes/inbox                  # export new highlights into your notes
kobo2md --output ~/notes/inbox --dry-run        # show what would be exported
kobo2md --output ~/notes/inbox --tag books      # custom tags (default: kobo)
kobo2md --output ~/notes/inbox --notes ~/notes  # skip creation of highlights already in notes
kobo2md --db ~/backup/KoboReader.sqlite --device my-libra --output ~/notes/kobo  # read a copied database instead of a connected Kobo
```

Every connected Kobo is found automatically, whatever its volume is called
(`KOBOeReader`, `KOBOeReader 1`, …), and each is exported in turn with its own
[delta](#delta). On Linux, kobo2md looks at the FAT/exFAT mounts in
`/proc/mounts`; on macOS, at `/Volumes`; on Windows, at every drive letter.
Use `--db` to read a single database instead. If one Kobo can't be read, the
others are still exported and the exit status is `1`.

With two Kobos connected, each one's results come under its serial number:

```console
$ kobo2md --output ~/notes/kobo
== N000000000001 (/run/media/you/KOBOeReader)
✓ /home/you/notes/kobo/Lorem Ipsum - Dolor sit amet consectetur adipiscing elit.md
✓ /home/you/notes/kobo/Dolor Sit Amet - Sed do eiusmod tempor incididunt ut labore et dolore magna.md
2 note(s) from 2 book(s) on N000000000001.
== N000000000002 (/run/media/you/KOBOeReader 1)
Nothing new from N000000000002 since 2026-09-14 21:03:47.
```

Set your defaults once instead of passing `--output` and `--notes` every time:

```sh
export KOBO2MD_OUTPUT=~/notes/kobo
export KOBO2MD_NOTES=~/notes       # see Delta
```

### Options

Every option has a long form; the common ones also have a short one.
Each `KOBO2MD_*` variable is named after the option it sets.

| Option | Description |
|---|---|
| `-o, --output <dir>` | Output directory (default: `$KOBO2MD_OUTPUT`, else the current directory) |
| `-d, --db <file>` | `KoboReader.sqlite` to read (default: `$KOBO2MD_DB`, else every connected Kobo) |
| `-D, --device <name>` | Name to keep the delta date under (default: the Kobo's serial number, else `default`); needs `--db` when several Kobos are connected |
| `--notes <dir>` | Folder to search, with its subfolders, for highlights already exported; repeatable (default: `$KOBO2MD_NOTES`, `:`-separated, `;` on Windows, else the output directory) |
| `--state <file>` | State file with the delta dates (default: `$KOBO2MD_STATE`, else see [Delta](#delta)) |
| `-t, --tag <tag>` | Tag for the notes; repeatable (default: `kobo`) |
| `--since <date>` | Export what changed after `YYYY-MM-DD[ HH:MM:SS]` (UTC) instead of since the last run |
| `-a, --all` | Consider every highlight, not just the delta |
| `-n, --dry-run` | Show what would be exported without writing |
| `-h, --help` | Show help |

## Output

Each highlight becomes a note named `<Book> - <first words of the highlight>.md`.
The highlight is cut after about 60 characters, at the end of its last whole
word, with no trailing punctuation:

```markdown
---
title: "Lorem Ipsum"
author:
  - "[[Jane Doe]]"
type: "note"
highlighted: 2024-01-02
created: 2026-10-07
kobo_id: "6f1c…"
kobo_hash: "9b2e…"
tags:
  - "kobo"
---
> Lorem ipsum dolor sit amet

Your note from the Kobo, if any.
```

`highlighted` is the date you made the highlight on the Kobo and `created` the
date it was exported. `type` is `highlight`, or `note` when you typed a note on
the Kobo. Bookmarks without highlighted text or a note are skipped.

Authors are written as wiki-style `[[links]]`. Editors that support them turn
each into a link to a note about the author; others show them as plain text.

Note names work on Linux, macOS and Windows: characters Windows forbids (and
`#^[]`, which break wiki-style links) become spaces, reserved names like `CON`
get a `_` prefix, trailing dots and spaces are removed, and names stay under
200 bytes. Clashes, including ones that differ only by case, get ` 1`, ` 2`, …
suffixes.

## Delta

Each run exports only what was highlighted or changed since the last run from
the same Kobo. Each Kobo is recognized by its serial number, read from
`.kobo/version` on the device, so several e-readers each keep their own date.
The dates are kept outside your notes folder, in a state file:

| OS | State file |
|---|---|
| Linux | `$XDG_STATE_HOME/kobo2md/state.json`, else `~/.local/state/kobo2md/state.json` |
| macOS | `~/Library/Application Support/kobo2md/state.json` |
| Windows | `%LOCALAPPDATA%\kobo2md\state.json` |

```json
{
  "devices": {
    "N000000000001": { "last_sync": "2026-10-02 10:21:24" }
  }
}
```

`last_sync` is the newest highlight date on the device, in UTC as the Kobo
stores it. Dates more than a day ahead of your computer's clock, from a Kobo
whose clock is wrong or a database that isn't really from a Kobo, are left out
of it with a warning: otherwise every highlight made before that date would be
skipped. A `last_sync` already in the future is ignored, and that Kobo's
highlights are all looked at again; ones already exported aren't written twice.
Use `--state` or `$KOBO2MD_STATE` for another file, and `--device`
when reading a copied database with no `version` file next to it (otherwise
its date is kept under `default`).

Each note also records its highlight's `kobo_id`, so a highlight already in
your notes is never written twice, even with `--all`, after deleting the
state file, or when the same highlight is on several Kobos.

kobo2md looks for these IDs in every `.md` file in the output folder and its
subfolders. If you move exported notes elsewhere, for example from an inbox
into the rest of your notes, pass the folders they go to with `--notes`
(repeatable), or set `$KOBO2MD_NOTES`:

```sh
kobo2md --output ~/notes/inbox --notes ~/notes
```

`--notes` replaces the output folder as the place to look, so include the
output folder in it, as above, if it isn't already inside. Hidden folders
such as `.git`, `.obsidian` or `.trash` are skipped, so a highlight whose
note you deleted to the trash can be exported again.

### Notes changed on the Kobo

When you edit or delete the note you typed on the Kobo for a highlight that is
already exported, the next run brings its Markdown note up to date:

```console
↻ /home/you/notes/Lorem Ipsum - Dolor sit amet consectetur adipiscing elit.md
1 note(s) updated on N000000000001.
```

Only the text below the front matter is rewritten; the note keeps its name,
folder and properties, including tags you added. kobo2md only does this if you
haven't changed that text since it was exported: `kobo_hash` is a fingerprint
of the text as it was written. If you have, for example by adding your own
thoughts below the quote, the note is left as is and reported, so you can
bring the change over yourself:

```console
~ /home/you/notes/Lorem Ipsum - Dolor sit amet consectetur adipiscing elit.md: changed on the Kobo, but you edited the note; left as is
```

Notes exported before kobo2md had `kobo_hash` are reported the same way.
Changing only a highlight's colour leaves its note untouched.

## Run when the Kobo is connected

On Linux with systemd and an automounter such as udiskie, a user service can
run kobo2md whenever the Kobo is mounted. Save this as
`~/.config/systemd/user/kobo2md.service`, changing the folders:

```ini
[Unit]
Description=Export Kobo highlights to Markdown
After=run-media-%u-KOBOeReader.mount
BindsTo=run-media-%u-KOBOeReader.mount

[Service]
Type=oneshot
ExecStart=%h/.local/bin/kobo2md --db "/run/media/%u/KOBOeReader/.kobo/KoboReader.sqlite" --output "%h/notes/inbox" --notes "%h/notes"

[Install]
WantedBy=run-media-%u-KOBOeReader.mount
```

```sh
systemctl --user daemon-reload
systemctl --user enable kobo2md.service
journalctl --user -u kobo2md      # what the last runs did
```

`--db` makes the service read only the volume that started it, not every
drive connected at the time. Any drive labelled `KOBOeReader` starts it,
Kobo or not, which is why kobo2md treats the database as untrusted (see
[How it works](#how-it-works)).

systemd doesn't look for commands in `~/.local/bin`, hence the full
`%h/.local/bin/kobo2md` path, nor read your shell's `KOBO2MD_*` variables,
hence `--output` and `--notes`; drop `--notes` if you leave exported notes in the
output folder. The unit name comes from the mount point:
`systemd-escape -p --suffix=mount /run/media/$USER/KOBOeReader`.

## How it works

kobo2md copies `.kobo/KoboReader.sqlite` from the e-reader to a temporary
folder and reads that copy, so it never writes to the device. Highlights come
from the `Bookmark` table, joined with `content` for the book title and author.

Any drive with a `.kobo` folder is read, and a book's text can come from
anyone, so kobo2md doesn't trust what it reads:

- The database copy is opened read-only, with SQLite's defensive settings, and
  must hold real `Bookmark` and `content` tables. A database over 1 GiB is not
  read, a query that runs for over 60 seconds is stopped, and text that isn't
  valid UTF-8 is read with `�` in place of the bad bytes.
- In the highlight and in the note you typed on the Kobo, `\`, `` ` ``, `[`, a
  `~~~` starting a line and an `&` starting an entity are escaped with a
  backslash, and `<` is written as `&lt;`. Rendered, the text looks as written,
  but a book can't add HTML, links, embeds, code blocks (which plugins such as
  Dataview could run) or Templater `<% %>` commands to your notes. In the front
  matter, `<` in a title or author is written as `\u003c`, which YAML reads
  back as `<`.
- Highlights whose ID isn't the usual Kobo format are skipped with a warning,
  as their `kobo_id` couldn't be read back.
- New notes never overwrite a file or write through a symlink, and files in
  the notes folders that aren't regular files are skipped.
- Control characters in names are not printed to the terminal, and a serial
  number in `.kobo/version` that isn't letters, digits, `-` or `_` is ignored,
  so the delta date is kept under `default`.

## License

[MIT](LICENSE)
