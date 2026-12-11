"""Archive windows, and a ZIP backup of archived conversations.

Archiving itself is a mark in cs's settings (see `ui.archive_sessions`); the
store is never written. The ZIP is a portable copy, not a move.
"""

from __future__ import annotations

import calendar
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from . import db, events, export, redact, ui

PRESETS = (("1y", "1 year"), ("6m", "6 months"), ("3m", "3 months"), ("30d", "30 days"))


def shift_months(day: date, months: int) -> date:
    """`day` moved by whole calendar months, clamped at shorter month ends."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def cutoff(keep: str, today: date | None = None) -> str:
    """First UTC date to keep, clamped at the end of shorter months.

    `keep` is a window (30d, 3m, 1y) or that date itself (2026-03-31).
    """
    today = today or datetime.now(timezone.utc).date()
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", keep):
        try:
            when = date.fromisoformat(keep)
        except ValueError:
            raise ValueError(f"{keep} is not a date") from None
        if when > today:
            raise ValueError(f"{keep} is in the future")
        return when.isoformat()
    if not re.fullmatch(r"[1-9][0-9]{0,6}[dmy]", keep):
        raise ValueError("expects a window like 45d, 2m, 18m or 2y, or a date like 2026-03-31")
    amount, unit = int(keep[:-1]), keep[-1]
    try:
        if unit == "d":
            return (today - timedelta(days=amount)).isoformat()
        return shift_months(today, -(amount * 12 if unit == "y" else amount)).isoformat()
    except (OverflowError, ValueError) as exc:
        raise ValueError("--older-than window is too large") from exc


def _inventory(root: Path, digest: bool = False) -> list[tuple[str, str, int, str]]:
    """Every entry under root: path, kind, size and, with digest, what it holds."""
    found = []
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(folder, name)
            info = os.lstat(path)
            rel = os.path.relpath(path, root)
            if stat.S_ISLNK(info.st_mode):
                found.append((rel, "link", info.st_size, os.readlink(path)))
            elif stat.S_ISDIR(info.st_mode):
                found.append((rel, "dir", 0, ""))
            else:
                found.append((rel, "file", info.st_size, _sha256(path) if digest else ""))
    return sorted(found)


def _sha256(path: str) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _move(src: Path, dest: Path) -> str | None:
    """Rename; across disks, copy, check every byte, then remove the original.

    Once dest is in place the move counts: an original that will not fully
    delete is already out of the way at .<id>.moved, and that is returned.
    """
    try:
        os.rename(src, dest)
        return None
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    partial = dest.with_name(f".{dest.name}.partial")
    trash = src.with_name(f".{src.name}.moved")
    shutil.rmtree(partial, ignore_errors=True)
    shutil.copytree(src, partial, symlinks=True)
    if _inventory(src, digest=True) != _inventory(partial, digest=True):
        shutil.rmtree(partial, ignore_errors=True)
        raise OSError(f"the copy of {src.name} did not match; the original is untouched")
    shutil.rmtree(trash, ignore_errors=True)
    try:
        os.rename(src, trash)
    except OSError:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    try:
        os.rename(partial, dest)
    except OSError:
        os.rename(trash, src)
        shutil.rmtree(partial, ignore_errors=True)
        raise
    shutil.rmtree(trash, ignore_errors=True)
    return f"moved, but part of the original is left in {trash}" if trash.exists() else None


def move_files(ids, target: Path, progress=None) -> tuple[list[tuple[str, int]],
                                                          list[tuple[str, str]]]:
    """Move sessions' session-state folders into `target`. Nothing is deleted.

    Returns (moved id and bytes, skipped id and why). Running sessions and
    names already taken in `target` are skipped; restore_files undoes it.
    """
    home = db.default_db_path().parent.resolve()
    target = target.expanduser().resolve()
    if target.is_relative_to(home):
        raise ValueError(f"{target} is inside {home}; pick a folder outside it")
    target.mkdir(parents=True, exist_ok=True)
    state = db._session_state()
    running = {sid for sid, _pid in db.running_sessions()}
    todo = [sid for sid in ids if db._session_file(sid, "") is not None
            and (state / sid).is_dir() and not (state / sid).is_symlink()]
    moved, skipped, ready = [], [], []
    for sid in todo:
        dest = target / sid
        if sid in running:
            skipped.append((sid, "in use by a running Copilot CLI"))
        elif dest.exists():
            skipped.append((sid, f"{dest} already exists"))
        else:
            ready.append(sid)
    # Marked before moving, so an interruption or a failed write can never
    # leave a moved folder cs does not know about. A mark whose folder is
    # still live is harmless: state_dir prefers the live folder and
    # restore_files forgets the mark.
    if ready and not ui.mark_moved(dict.fromkeys(ready, str(target))):
        return [], skipped + [(sid, "could not record the move in settings; nothing moved")
                              for sid in ready]
    failed = {}
    for done, sid in enumerate(ready, 1):
        if progress:
            progress(done, len(ready))
        size = sum(n for _p, _k, n, _d in _inventory(state / sid))
        try:
            left = _move(state / sid, target / sid)
        except OSError as exc:
            skipped.append((sid, str(exc)))
            failed[sid] = None
            continue
        moved.append((sid, size))
        if left:
            skipped.append((sid, left))
    if failed:
        ui.mark_moved(failed)
    return moved, skipped


def restore_files(ids=None) -> tuple[list[str], list[tuple[str, str]]]:
    """Move folders that move_files moved back, all of them when ids is None."""
    marks = ui.moved_map()
    state = db._session_state()
    restored, skipped, forget = [], [], {}
    for sid in [s for s in (marks if ids is None else ids) if s in marks]:
        src, dest = Path(marks[sid]) / sid, state / sid
        if dest.exists() and not src.exists():
            forget[sid] = None  # never moved, or restored before the mark was cleared
            continue
        if dest.exists():
            skipped.append((sid, "Copilot has a new folder for it; both are kept"))
            continue
        if not src.is_dir():
            skipped.append((sid, f"not found in {marks[sid]}"))
            continue
        try:
            left = _move(src, dest)
        except OSError as exc:
            skipped.append((sid, str(exc)))
            continue
        forget[sid] = None
        restored.append(sid)
        if left:
            skipped.append((sid, left))
    if forget:
        ui.mark_moved(forget)
    return restored, skipped


def _text(value) -> str:
    return redact.one_line(redact.redact(str(value))) if value is not None else ""


def _markdown(conn: sqlite3.Connection, row: tuple) -> str:
    sid, active, summary, repo, cwd, expected_turns, nano = row
    detail = db.session_detail(conn, sid)
    if detail is None:
        path = db.log_session_path(sid)
        if path is None:
            raise OSError("a session log disappeared during export")
        before = path.stat()
        turns = events.log_transcript(sid, path)
        after = path.stat()
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            raise OSError("a session log changed during export")
        if len(turns) != expected_turns:
            raise OSError("could not read all turns from a session log")
        detail = summary, repo, cwd, "", "", active
    else:
        turns = db.session_transcript(conn, sid)
        detail = (*detail[:5], active)
    return export.transcript_markdown(
        tuple(_text(value) for value in detail), _text(sid),
        [(_text(index), prompt, reply, _text(stamp)) for index, prompt, reply, stamp in turns],
        nano,
    )


def write(ids: list[str], output: Path) -> tuple[Path, int]:
    """Write the given sessions to a complete ZIP, then publish it at an unused path."""
    output = output.expanduser()
    target = output.parent.resolve() / output.name
    if target.is_relative_to(db.default_db_path().parent.resolve()):
        raise ValueError("choose an archive destination outside COPILOT_HOME")
    if target.exists() or target.is_symlink():
        raise FileExistsError("the archive destination already exists")
    with closing(db.connect(fatal=False)) as conn:
        conn.execute("BEGIN")
        found = db.sessions_by_id(conn, ids)
        rows = [found[sid] for sid in ids if sid in found]
        if not rows:
            return target, 0
        fd, name = tempfile.mkstemp(prefix=".cs-archive-", dir=target.parent)
        partial = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                with ZipFile(handle, "w", compression=ZIP_DEFLATED) as package:
                    entries = []
                    for index, row in enumerate(rows, 1):
                        member = f"sessions/{index:06d}.md"
                        package.writestr(member, _markdown(conn, row))
                        entries.append({"file": member, "id": _text(row[0]),
                                        "last_active": row[1], "summary": _text(row[2])})
                    package.writestr("manifest.json", json.dumps({
                        "sessions": entries,
                    }, ensure_ascii=False, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            # Unlike a rename, a hard link fails if another process has
            # already put a file at the destination.
            os.link(partial, target)
        finally:
            partial.unlink(missing_ok=True)
    return target, len(rows)
