#!/usr/bin/env python3
"""kobo2md — export Kobo highlights and notes to Markdown notes, one per highlight.

Only highlights created or changed since the last run are exported (the delta),
and each note records its Kobo bookmark ID so a highlight is never written twice.
"""

import argparse
import contextlib
import glob
import hashlib
import json
import os
import pathlib
import re
import string
import sqlite3
import sys
import tempfile
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone

KOBO_DB = os.path.join('.kobo', 'KoboReader.sqlite')
# Where to look without a mount table; a Kobo's volume can be KOBOeReader, 'KOBOeReader 1', …
MOUNT_GLOBS = ['/Volumes/*', '/run/media/*/*', '/media/*/*', '/media/*', '/mnt/*']
KOBO_FS_TYPES = {'vfat', 'msdos', 'exfat', 'fuseblk'}
EPOCH = '1970-01-01 00:00:00'
MAX_NAME_BYTES = 200
SNIPPET_CHARS = 60
# Left over at the end of a cut name: spaces and punctuation that don't end a word.
TRAILING = ' .,;:-–—'
WINDOWS_RESERVED = re.compile(r'^(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(\..*)?$', re.IGNORECASE)
KOBO_ID = re.compile(r'^kobo_id: "([^"\n]+)"$', re.MULTILINE)
KOBO_HASH = re.compile(r'^kobo_hash: "([0-9a-f]+)"$', re.MULTILINE)
FRONT_MATTER = re.compile(r'\A(---\n.*?\n---\n)(.*)\Z', re.DOTALL)
# A serial number as found in .kobo/version; anything else isn't trusted as a device name.
SERIAL = re.compile(r'[A-Za-z0-9_-]{1,64}')
# Characters in a book's text that Markdown or a notes app would act on: links and
# [[embeds]], and code spans, which plugins such as Dataview run. < is written as &lt;
# instead, so no HTML tag or Templater <% command is left in the file.
MARKDOWN_SPECIAL = re.compile(r'([\\`\[])')
# An & that starts an entity, which would otherwise show as the character it stands for.
ENTITY_AMP = re.compile(r'&(?=#?[A-Za-z0-9]+;)')
# A highlight ID as the Kobo writes it (a UUID); anything else can't be stored safely.
SAFE_ID = re.compile(r'[A-Za-z0-9._:-]{1,128}')
# Longest a database may take to read before it is given up on.
QUERY_SECONDS = 60
# Largest database (with its -wal and -shm files) read; a Kobo's is far smaller.
MAX_DB_BYTES = 1 << 30
# How far past this computer's clock a date may be before it is taken as wrong.
FUTURE_MARGIN = timedelta(days=1)

QUERY = '''
SELECT b.BookmarkID, b.Type, b.Text, b.Annotation, b.DateCreated, b.DateModified,
       b.VolumeID, c.Title, c.Attribution
FROM Bookmark b
JOIN content c ON b.VolumeID = c.ContentID
WHERE COALESCE(TRIM(b.Text), '') != '' OR COALESCE(TRIM(b.Annotation), '') != ''
ORDER BY c.Title, b.VolumeID, b.ContentID, b.ChapterProgress, b.DateCreated
'''


def shown(text):
    """`text` safe to print: control and format characters, such as escape sequences
    or bidi overrides in a device or file name, become U+FFFD."""
    return ''.join('�' if unicodedata.category(c) in ('Cc', 'Cf') else c for c in str(text))


def say(message, err=False):
    print(shown(message), file=sys.stderr if err else sys.stdout)


def mount_points():
    if os.name == 'nt':
        return [f'{letter}:\\' for letter in string.ascii_uppercase]
    try:
        # Linux: the mount table, FAT-family file systems only, so a stalled network
        # share can't hang the scan. Spaces in mount points are escaped as \040.
        with open('/proc/mounts', encoding='utf-8') as f:
            return [
                re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), line.split()[1])
                for line in f if line.split()[2] in KOBO_FS_TYPES
            ]
    except OSError:
        # macOS and other systems without /proc.
        return [p for pattern in MOUNT_GLOBS for p in glob.glob(pattern)]


def find_databases():
    """KoboReader.sqlite on every connected Kobo, whatever its volume is called."""
    found = {}
    for point in mount_points():
        db = os.path.join(point, KOBO_DB)
        if os.path.isfile(db):
            found.setdefault(os.path.realpath(db), db)
    return sorted(found.values())


def normalize_date(value):
    """Kobo dates come as '2024-05-01T12:34:56Z', '...T12:34:56.000' and so on."""
    if not value:
        return EPOCH
    value = value.strip().replace('Z', '')
    try:
        return datetime.fromisoformat(value).strftime('%Y-%m-%d %H:%M:%S')
    except ValueError:
        raise ValueError(f'invalid date: {value!r}')


def since_date(value):
    """--since, checked before any Kobo is read."""
    try:
        return normalize_date(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def safe_filename(title):
    """A note name valid on Linux, macOS and Windows."""
    name = clean_name(title) or 'Untitled'
    # Windows reserves device names.
    return f'_{name}' if WINDOWS_RESERVED.match(name) else name


def clean_name(text):
    """`text` as part of a note name, cut at a whole word; may be empty."""
    name = unicodedata.normalize('NFC', text or '')
    # Drop invisible format characters (soft hyphens, zero-width spaces, …).
    name = ''.join(c for c in name if unicodedata.category(c) != 'Cf')
    # Windows forbids <>:"/\\|?* and control characters; # ^ [ ] break wiki-style [[links]].
    # C1 controls (\x80-\x9f) go too, as some terminals act on them when the name is printed.
    name = re.sub(r'[\\/:*?"<>|#^\[\]\x00-\x1f\x7f-\x9f]', ' ', name)
    name = re.sub(r'\s+', ' ', name).strip().lstrip('.')
    # Keep well under the 255-byte name limit, leaving room for ' 99.md'.
    # word_prefix also drops trailing dots and spaces, which Windows doesn't allow.
    return word_prefix(name, name.encode('utf-8')[:MAX_NAME_BYTES].decode('utf-8', 'ignore'))


def word_prefix(text, cut):
    """Back `cut`, a prefix of `text`, up to the end of its last whole word."""
    if len(cut) < len(text) and not text[len(cut)].isspace() and ' ' in cut.strip():
        cut = cut.rstrip().rsplit(' ', 1)[0]
    return cut.rstrip(TRAILING)


def yaml_str(value):
    """`value` as a one-line YAML string. < is written as \\u003c, which YAML reads back
    as <, so a book's title or author can't leave a Templater <% command in the file."""
    text = json.dumps(re.sub(r'\s+', ' ', value).strip(), ensure_ascii=False)
    return text.replace('<', '\\u003c')


def split_authors(attribution):
    return [a.strip() for a in re.split(r'\s*(?:,|;|&|\band\b)\s*', attribution or '') if a.strip()]


def as_text(value):
    """A database value as text, whatever type the column really holds."""
    if value is None:
        return ''
    if isinstance(value, bytes):
        return value.decode('utf-8', 'replace')
    return str(value)


def query_database(path):
    """Run QUERY on a database that may not come from a Kobo at all.

    Any volume with a .kobo folder is read, so the file is treated as untrusted:
    opened read-only, its schema not trusted to call functions, Bookmark and content
    required to be plain tables, text that isn't UTF-8 read as best it can be, and
    the query given QUERY_SECONDS at most.
    """
    uri = pathlib.Path(path).resolve().as_uri() + '?mode=ro'
    # Close the connection before the folder is removed: Windows can't delete open files.
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.text_factory = lambda b: b.decode('utf-8', 'replace')
        if hasattr(sqlite3, 'SQLITE_DBCONFIG_DEFENSIVE'):  # Python 3.12+
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        conn.execute('PRAGMA trusted_schema = OFF')
        # A plain table's SQL starts with CREATE TABLE (SQLite stores it that way); a
        # virtual table's can't, whatever comment or spacing a crafted file puts first.
        tables = {name for (name,) in conn.execute(
            "SELECT lower(name) FROM sqlite_master WHERE type = 'table' "
            "AND sql LIKE 'CREATE TABLE%'")}
        missing = [t for t in ('Bookmark', 'content') if t.lower() not in tables]
        if missing:
            raise ValueError(f'not a Kobo database: no {" or ".join(missing)} table')
        deadline = time.monotonic() + QUERY_SECONDS
        conn.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
        try:
            return conn.execute(QUERY).fetchall()
        except sqlite3.OperationalError:
            if time.monotonic() > deadline:
                raise ValueError(f'database took over {QUERY_SECONDS} s to read; not a Kobo database?')
            raise


def copy_limited(src, dst, budget):
    """Copy `src` to `dst`, giving up once more than `budget` bytes have been read.

    Returns the budget left. Counting while copying, rather than checking the size
    first, also holds for a file that grows while it is read.
    """
    with open(src, 'rb') as fin, open(dst, 'xb') as fout:
        while True:
            chunk = fin.read(1 << 20)
            if not chunk:
                return budget
            budget -= len(chunk)
            if budget < 0:
                raise ValueError(f'database over {MAX_DB_BYTES >> 20} MiB; not a Kobo database?')
            fout.write(chunk)


def read_highlights(db_path):
    # Work on a copy: the device may still be writing, and we never want to touch it.
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, 'KoboReader.sqlite')
        budget = copy_limited(db_path, copy, MAX_DB_BYTES)
        for suffix in ('-wal', '-shm'):
            # isfile: a pipe in their place would make reading wait forever.
            if os.path.isfile(db_path + suffix):
                budget = copy_limited(db_path + suffix, copy + suffix, budget)
        rows = query_database(copy)
    unsafe = [r for r in rows if not SAFE_ID.fullmatch(as_text(r[0]))]
    if unsafe:
        # Its kobo_id couldn't be read back, so it would be exported again on every run.
        say(f'~ {len(unsafe)} highlight(s) with an unexpected ID skipped', err=True)
    return [
        {
            'id': as_text(r[0]),
            'type': as_text(r[1]),
            'text': as_text(r[2]).strip(),
            'annotation': as_text(r[3]).strip(),
            'created': normalize_date(as_text(r[4])),
            'modified': normalize_date(as_text(r[5])),
            'volume': as_text(r[6]),
            'title': as_text(r[7]) or 'Untitled',
            'author': as_text(r[8]),
        }
        for r in rows if SAFE_ID.fullmatch(as_text(r[0]))
    ]


def escape_line(line):
    """One line of text, shown as written rather than turned into HTML, links, code
    or Templater commands. Escaping a whole line at a time, indentation included,
    means a ~~~ fence is caught wherever it starts."""
    rest = line.lstrip()
    indent = line[:len(line) - len(rest)]
    rest = ENTITY_AMP.sub(r'\\&', MARKDOWN_SPECIAL.sub(r'\\\1', rest)).replace('<', '&lt;')
    return indent + ('\\' + rest if rest.startswith('~~~') else rest)


def render_body(h):
    """The part of a note that comes from the Kobo: the highlight, then your note.

    Both are escaped: the highlight comes from the book, which may be anyone's, and
    any drive with a .kobo folder is read, so even the note may not be yours.
    """
    lines = []
    if h['text']:
        text = re.sub(r'[ \t]+', ' ', h['text'])
        text = re.sub(r'\n\s*\n\s*', '\n\n', text)  # one blank line between paragraphs
        lines += ['> ' + escape_line(line.strip()) if line.strip() else '>'
                  for line in text.splitlines()]
    if h['annotation']:
        if h['text']:
            lines.append('')
        # splitlines splits on more than Markdown does, so no line escapes unchecked.
        lines += [escape_line(line) for line in h['annotation'].splitlines()]
    return '\n'.join(lines) + '\n'


def body_hash(body):
    """Fingerprint of a note's body, to tell whether it was edited since it was written.

    Ignores line endings and trailing whitespace, which editors and sync tools may change.
    """
    body = body.replace('\r\n', '\n').rstrip()
    return hashlib.sha256(body.encode('utf-8')).hexdigest()[:16]


def render_note(h, tags):
    body = render_body(h)
    lines = ['---', f'title: {yaml_str(h["title"])}', 'author:']
    # [ or ] in a name would end its [[link]] early.
    authors = split_authors(re.sub(r'[\[\]]', ' ', h['author']))
    lines += [f'  - {yaml_str(f"[[{a}]]")}' for a in authors]
    lines += [
        f'type: {yaml_str(h["type"] or "highlight")}',
        f'highlighted: {h["created"][:10]}',
        f'created: {date.today().isoformat()}',
        f'kobo_id: {yaml_str(h["id"])}',
        f'kobo_hash: "{body_hash(body)}"',
        'tags:',
    ]
    lines += [f'  - {yaml_str(t)}' for t in tags]
    lines += ['---']
    return '\n'.join(lines) + '\n' + body


def update_note(path, h, dry_run):
    """Bring an exported note up to date with its highlight on the Kobo.

    Returns 'same' when the note already says what the Kobo does, 'updated' when its
    body was rewritten, 'edited' when it was left alone because you changed it since
    it was exported, and 'unknown' when it was exported before kobo_hash existed.
    The front matter, name and folder are kept as they are.
    """
    try:
        with open(path, encoding='utf-8', newline='') as f:
            content = f.read()
    except UnicodeDecodeError:
        return 'edited'
    match = FRONT_MATTER.match(content.replace('\r\n', '\n'))
    if not match:
        return 'edited'
    front, body = match.groups()
    new_body = render_body(h)
    if body_hash(body) == body_hash(new_body):
        return 'same'  # e.g. only the highlight colour changed
    stored = KOBO_HASH.search(front)
    if not stored:
        return 'unknown'
    if stored[1] != body_hash(body):
        return 'edited'
    if not dry_run:
        front = KOBO_HASH.sub(f'kobo_hash: "{body_hash(new_body)}"', front)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(front + new_body)
    return 'updated'


def note_base(h):
    """'<Book> - <first words of the highlight>', cut on a word boundary."""
    snippet = clean_name(h['text'] or h['annotation'])
    snippet = word_prefix(snippet, snippet[:SNIPPET_CHARS])
    # Shorten a long book title so the snippet still fits in the name.
    title = clean_name(h['title']) or 'Untitled'
    title = word_prefix(title, title.encode('utf-8')[:MAX_NAME_BYTES // 2].decode('utf-8', 'ignore'))
    return safe_filename(f'{title} - {snippet}' if snippet else title)


def unique_path(out_dir, base, taken):
    path = os.path.join(out_dir, f'{base}.md')
    i = 1
    # macOS and Windows file systems are case-insensitive: 'Dune' and 'dune' collide.
    # lexists: a symlink, even a broken one, counts as taken, so no note is written through it.
    while os.path.lexists(path) or path.casefold() in taken:
        path = os.path.join(out_dir, f'{base} {i}.md')
        i += 1
    taken.add(path.casefold())
    return path


def exported_notes(notes_dirs):
    """The note of each highlight already exported, by ID, from the kobo_id property of every note under notes_dirs."""
    paths = set()
    for top in notes_dirs:
        for root, subdirs, files in os.walk(top):
            # Skip .git, .obsidian, .trash and the like.
            subdirs[:] = [d for d in subdirs if not d.startswith('.')]
            paths.update(os.path.join(root, name) for name in files if name.endswith('.md'))
    notes = {}
    for path in sorted(paths):
        # Skip broken symlinks, pipes and the like: reading a pipe would wait forever.
        if not os.path.isfile(path):
            continue
        try:
            # Notes written by other tools may not be UTF-8; the kobo_id line still is.
            with open(path, encoding='utf-8', errors='replace') as f:
                for kobo_id in KOBO_ID.findall(f.read(4096)):
                    notes.setdefault(kobo_id, path)
        except OSError as exc:
            say(f'~ {path}: {exc.strerror or exc}; skipped, so its highlight may be exported again',
                err=True)
    return notes


def default_state_path():
    """Where per-user app state lives on each OS."""
    if sys.platform == 'win32':
        base = os.environ.get('LOCALAPPDATA') or os.path.expanduser(r'~\AppData\Local')
    elif sys.platform == 'darwin':
        base = os.path.expanduser('~/Library/Application Support')
    else:
        base = os.environ.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state')
    return os.path.join(base, 'kobo2md', 'state.json')


def device_id(db_path):
    """The Kobo's serial number: the first field of .kobo/version, next to the database."""
    try:
        with open(os.path.join(os.path.dirname(db_path), 'version'), encoding='utf-8') as f:
            serial = f.read().split(',')[0].strip()
    except (OSError, UnicodeDecodeError):
        return None
    return serial if SERIAL.fullmatch(serial) else None


def load_state(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    # Write then rename, so an interrupted run never leaves a broken state file.
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=2)
        f.write('\n')
    os.replace(tmp, path)


def export_device(db, device, args, state, out_dir, done, taken, tags):
    """Export one Kobo's delta, and update the notes of highlights changed since they were exported.

    `done` maps the ID of every highlight already exported to its note.
    Returns the number of notes written.
    """
    # Later than this, a date can only come from a wrong clock or a crafted database.
    # Kobo dates are UTC; the margin allows for this computer's clock being off.
    future = (datetime.now(timezone.utc).replace(tzinfo=None) + FUTURE_MARGIN).strftime('%Y-%m-%d %H:%M:%S')
    last_sync = state.get('devices', {}).get(device, {}).get('last_sync', EPOCH)
    if last_sync > future:
        # Kept from a run before future dates were ignored. Starting over is safe:
        # highlights already exported are recognized by their kobo_id.
        say(f'~ {device}: delta date {last_sync} is in the future; looking at every highlight', err=True)
        last_sync = EPOCH
    if args.all:
        since = EPOCH
    elif args.since:
        since = args.since
    else:
        since = last_sync
    highlights = read_highlights(db)

    delta = [h for h in highlights if h['created'] > since or h['modified'] > since]
    if not delta:
        say(f'Nothing new from {device} since {since}.')
        return 0

    dry = ' (dry run)' if args.dry_run else ''
    updated = 0
    for h in delta:
        path = done.get(h['id'])
        # Skip notes not exported yet, and ones written in this run from another Kobo.
        if path is None or path.casefold() in taken:
            continue
        result = update_note(path, h, args.dry_run)
        if result == 'updated':
            updated += 1
            say(f'↻ {path}{dry}')
        # Report a note left as is once, not on every run with --all or an old --since.
        elif h['modified'] > last_sync and result == 'edited':
            say(f'~ {path}: changed on the Kobo, but you edited the note; left as is')
        elif h['modified'] > last_sync and result == 'unknown':
            say(f'~ {path}: changed on the Kobo, but the note was exported by an older '
                'kobo2md; left as is')

    new = [h for h in delta if h['id'] not in done]
    for h in new:
        path = unique_path(out_dir, note_base(h), taken)
        if not args.dry_run:
            # 'x': never overwrite, nor follow a symlink put there since unique_path looked.
            with open(path, 'x', encoding='utf-8') as f:
                f.write(render_note(h, tags))
        done[h['id']] = path  # the same highlight can be on several Kobos
        say(f'✓ {path}{dry}')

    # A date in the future would become the delta date, and every highlight made
    # before it, so every new one, would then be skipped. Those dates are left out.
    dates = [d for h in highlights for d in (h['created'], h['modified'])]
    ahead = sum(1 for h in highlights if max(h['created'], h['modified']) > future)
    if ahead:
        say(f'~ {device}: {ahead} highlight(s) dated in the future, not used for the delta; '
            "is the Kobo's clock right?", err=True)
    if not args.dry_run:
        latest = max([d for d in dates if d <= future], default=EPOCH)
        entry = state.setdefault('devices', {}).setdefault(device, {})
        entry['last_sync'] = max(latest, last_sync)
    books = len({h['volume'] for h in new})
    done_here = [f'{len(new)} note(s) from {books} book(s)'] if new else []
    done_here += [f'{updated} note(s) updated'] if updated else []
    say(f'{", ".join(done_here)} on {device}.' if done_here else f'Nothing new to add from {device}.')
    return len(new)


def main():
    parser = argparse.ArgumentParser(
        description='Export Kobo highlights and notes to Markdown notes, one per highlight. '
                    'Only highlights created or changed since the last run are exported.')
    parser.add_argument('-o', '--output', metavar='DIR', default=os.environ.get('KOBO2MD_OUTPUT', '.'),
                        help='output directory (default: $KOBO2MD_OUTPUT, else the current directory)')
    parser.add_argument('-d', '--db', metavar='FILE', default=os.environ.get('KOBO2MD_DB'),
                        help='path to KoboReader.sqlite (default: $KOBO2MD_DB, else every connected Kobo)')
    parser.add_argument('-D', '--device', metavar='NAME',
                        help='name to keep the delta date under (default: the Kobo serial number, else "default")')
    parser.add_argument('--notes', metavar='DIR', action='append',
                        help='folder to search recursively for notes already exported, e.g. where you '
                             'move them out of --output; repeatable (default: $KOBO2MD_NOTES, '
                             f'{os.pathsep}-separated, else the output directory)')
    parser.add_argument('--state', metavar='FILE', default=os.environ.get('KOBO2MD_STATE'),
                        help=f'state file holding the delta dates (default: $KOBO2MD_STATE, else {default_state_path().replace("%", "%%")})')
    parser.add_argument('-t', '--tag', metavar='TAG', action='append', dest='tags',
                        help='tag to add to the notes; repeatable (default: kobo)')
    parser.add_argument('--since', metavar='DATE', type=since_date,
                        help='export highlights changed after DATE, as "YYYY-MM-DD[ HH:MM:SS]" in UTC, '
                             'instead of since the last run')
    parser.add_argument('-a', '--all', action='store_true',
                        help='consider every highlight, not just the delta (already-exported ones are still skipped)')
    parser.add_argument('-n', '--dry-run', action='store_true',
                        help='show what would be exported without writing anything')
    args = parser.parse_args()
    # A Windows console or a redirected stdout may not be able to encode ✓, ✗ or book titles.
    # Line buffering keeps errors next to their device's header when output is piped.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors='replace', line_buffering=True)
    tags = args.tags or ['kobo']

    if args.db:
        if not os.path.isfile(args.db):
            say(f'✗ {args.db} not found.', err=True)
            return 1
        dbs = [args.db]
    else:
        dbs = find_databases()
        if not dbs:
            say('✗ No Kobo found. Is your Kobo connected and mounted? (or pass --db)', err=True)
            return 1
        if args.device and len(dbs) > 1:
            say(f'✗ --device needs --db when several Kobos are connected ({len(dbs)} found).', err=True)
            return 2

    out_dir = os.path.expanduser(args.output)
    os.makedirs(out_dir, exist_ok=True)
    notes = args.notes or [d for d in os.environ.get('KOBO2MD_NOTES', '').split(os.pathsep) if d]
    notes_dirs = [os.path.expanduser(d) for d in notes] or [out_dir]
    for d in notes_dirs:
        if not os.path.isdir(d):
            say(f'✗ {d}: no such folder (--notes).', err=True)
            return 1
    state_path = os.path.expanduser(args.state or default_state_path())
    try:
        state = load_state(state_path)
    except (OSError, json.JSONDecodeError) as exc:
        say(f'✗ {state_path}: {exc}', err=True)
        return 1

    try:
        done = exported_notes(notes_dirs)
    except OSError as exc:
        say(f'✗ {exc}', err=True)
        return 1
    taken = set()
    failed = False
    for db in dbs:
        device = args.device or device_id(db) or 'default'
        if len(dbs) > 1:
            say(f'== {device} ({os.path.dirname(os.path.dirname(db))})')
        try:
            export_device(db, device, args, state, out_dir, done, taken, tags)
        except (ValueError, sqlite3.Error, OSError) as exc:
            say(f'✗ {device}: {exc}', err=True)
            failed = True
            continue
        if not args.dry_run:
            save_state(state_path, state)  # after each Kobo, so one failing doesn't lose the others
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
