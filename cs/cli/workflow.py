"""Pins, annotations, and the daily AIU budget — sticky daily-workflow prefs."""

from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import date
from pathlib import Path

from .. import (
    archive,
    db,
    redact,
    ui,
)
from ._common import (
    _HOME_ACTIVE,
    _archived,
    _capture,
    _literal_ref,
    _note,
    _page,
    _resolve_ref,
    _stable_ref,
    _visible,
    _with_assets,
)


def _require_session(ref: str) -> str:
    """Resolve a ref and confirm the session exists in the store."""
    session_id = _resolve_ref(ref)
    conn = db.connect()
    try:
        detail = db.session_detail(conn, session_id)
    finally:
        conn.close()
    if detail is None and not db.log_session_path(session_id):
        print(f"error: session not found: {redact.one_line(redact.redact(session_id))}",
              file=sys.stderr)
        sys.exit(1)
    return session_id


def cmd_pin(ref: str) -> None:
    session_id = _require_session(ref)
    if not ui.pin_session(session_id):
        print("error: could not write settings", file=sys.stderr)
        sys.exit(1)
    print(f"  pinned {redact.one_line(redact.redact(session_id))[:8]}")


def cmd_unpin(ref: str) -> None:
    session_id = _resolve_ref(ref)
    if not ui.is_pinned(session_id):
        _require_session(_literal_ref(session_id))
    if not ui.unpin_session(session_id):
        print("error: could not write settings", file=sys.stderr)
        sys.exit(1)
    print(f"  unpinned {redact.one_line(redact.redact(session_id))[:8]}")


def cmd_pins() -> bool:
    """List pinned sessions. True when a full-screen listing ran."""
    # Through the package namespace, not an import here: an import inside
    # the function handed back the un-lifted listing, whose `show` could not
    # find the reader and raised KeyError on the first 'v'.
    _interactive_listing = globals()["_interactive_listing"]
    _render_listing = globals()["_render_listing"]

    ids = ui.pinned_ids()
    if not ids:
        text = (f"\n  {ui.DIM}No pinned sessions. Pin one with "
                f"'cs pin <ref>'.{ui.RST}\n\n")
        if _HOME_ACTIVE:
            return _page(text)
        print(text, end="")
        return False

    conn = db.connect()
    try:
        by_id = db.sessions_by_id(conn, ids)
    finally:
        conn.close()
    present = [by_id[sid] for sid in ids if sid in by_id]
    rows = _with_assets(_visible(present, show_all=True))
    unused, missing = len(present) - len(rows), len(ids) - len(present)
    omitted = ""
    if unused:
        omitted += f" · {unused} unused"
    if missing:
        omitted += f" · {missing} missing"
    title = f"Pinned · {len(rows)} session{'' if len(rows) == 1 else 's'}"
    if not rows:
        text = f"\n  No pinned sessions with recorded activity{omitted}.\n"
        if missing:
            text += "  Remove a missing pin with 'cs unpin <id>'.\n"
        if _HOME_ACTIVE:
            return _page(text + "\n")
        print(text)
        return False
    if sys.stdin.isatty() and sys.stdout.isatty():
        return _interactive_listing(rows, title + omitted, show_all=True)
    _render_listing(rows, title, show_all=True)
    if omitted:
        print(f"  {ui.DIM}Hidden pins{omitted}{ui.RST}\n")
    return False


def _sessions(count: int) -> str:
    return f"{count:,} session{'' if count == 1 else 's'}"


def _weight(rows: list[tuple], sizes: dict[str, int]) -> str:
    """How many sessions, and the disk their session-state folders hold."""
    if not rows:
        return _sessions(0)
    return f"{_sessions(len(rows))} · {ui.fmt_bytes(sum(sizes.get(r[0], 0) for r in rows))}"


def _tally(rows: list[tuple], sizes: dict[str, int] | None = None) -> str:
    """What a set of sessions adds up to: turns, AI credits, repos/dirs, disk."""
    turns = sum(r[5] or 0 for r in rows)
    credits = ui.fmt_aiu(sum(r[6] or 0 for r in rows))
    places = len({r[3] or r[4] for r in rows} - {""})
    many = "s" if places != 1 else ""
    return (f"{turns:,} turn{'s' if turns != 1 else ''} · "
            f"{'no credits' if credits == '-' else credits + ' AI credits'} · "
            f"{places:,} repo{many}/dir{many}"
            + (f" · {ui.fmt_bytes(sum(sizes.get(r[0], 0) for r in rows))} on disk"
               if sizes is not None else ""))


def _all_rows() -> list[tuple]:
    conn = db.connect()
    try:
        return db.recent_sessions(conn, 0)
    finally:
        conn.close()


def cmd_archive(refs: list[str]) -> None:
    """Archive sessions by reference. Only cs's settings change."""
    ids = list(dict.fromkeys(_require_session(ref) for ref in refs))
    conn = db.connect()
    try:
        rows = db.sessions_by_id(conn, ids)
    finally:
        conn.close()
    if not ui.archive_sessions({sid: rows[sid][1] or "" for sid in ids}):
        print("error: could not write settings", file=sys.stderr)
        sys.exit(1)
    width = min(shutil.get_terminal_size().columns, 96)
    print(f"  Archived {_sessions(len(ids))}.")
    _note("Hidden from Recent, Home and cs next. Still in 'cs all', search and "
          "reports, and back by itself when you work in it again.", width)
    for sid in ids:
        ref = _stable_ref(sid)
        if ref:
            print(f"  {ui.DIM}restore: cs unarchive {ref}{ui.RST}")


def _older_than(before: str, rows: list[tuple] | None = None) -> list[tuple]:
    """Finished sessions last active before `before`, excluding pins and running ones."""
    rows = _visible(_all_rows(), True) if rows is None else rows
    skip = ({sid for sid, _pid in db.running_sessions()}
            | set(ui.pinned_ids()) | _archived(rows))
    return [r for r in rows if r[0] not in skip and r[1] and r[1][:10] < before]


def _cutoff_label(before: str) -> str:
    day = date.fromisoformat(before)
    return f"last active before {day.day} {day:%b %Y}"


def cmd_archive_older(window: str, apply: bool) -> int:
    """Preview, or with `apply` archive, sessions idle for longer than `window`."""
    try:
        before = archive.cutoff(window.lower())
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    rows = _older_than(before)
    label = _cutoff_label(before)
    if not apply:
        globals()["_render_listing"](
            _with_assets(rows), f"Archive preview · {_sessions(len(rows))} {label}",
            show_all=True)
        if rows:
            print(f"  {_tally(rows, db.state_sizes())}; archiving hides them and "
                  "frees no disk.")
            print(f"  Nothing has changed. Run again with --yes to archive "
                  f"{'it' if len(rows) == 1 else 'them'}.\n")
        return 0
    if rows and not ui.archive_sessions({r[0]: r[1] for r in rows}):
        print("error: could not write settings", file=sys.stderr)
        return 1
    print(f"  Archived {_sessions(len(rows))} {label}.")
    if rows:
        print(f"  {ui.DIM}Browse them with 'cs archived'; 'cs unarchive --all' "
              f"brings every archived session back.{ui.RST}")
    return 0


def cmd_unarchive(refs: list[str], everything: bool = False) -> None:
    marks = ui.archived_map()
    if everything:
        ids = list(_archived(_all_rows()))
    else:
        ids = list(dict.fromkeys(_resolve_ref(ref) for ref in refs))
        for sid in ids:
            if sid not in marks:
                _require_session(_literal_ref(sid))
    if not ui.unarchive_sessions(None if everything else ids):
        print("error: could not write settings", file=sys.stderr)
        sys.exit(1)
    restored = len(ids) if everything else sum(sid in marks for sid in ids)
    print(f"  Restored {_sessions(restored)}.")
    _report_files(*archive.restore_files(None if everything else ids), "back to ~/.copilot")


def _report_files(done: list, skipped: list[tuple[str, str]], where: str) -> None:
    if done:
        print(f"  Moved the files of {_sessions(len(done))} {where}.")
    for sid, why in skipped:
        print(f"  {ui.DIM}left {_stable_ref(sid) or sid[:8]}: "
              f"{redact.one_line(redact.redact(why))}{ui.RST}")


def same_disk(target: Path) -> bool:
    try:
        return target.stat().st_dev == db._session_state().stat().st_dev
    except OSError:
        return False


def cmd_move_files(target: Path, progress=None) -> int:
    """Move archived sessions' session-state folders out of ~/.copilot."""
    try:
        moved, skipped = archive.move_files([r[0] for r in _archived_rows()],
                                            target, progress)
    except (OSError, ValueError) as exc:
        print(f"error: {redact.one_line(redact.redact(str(exc)))}", file=sys.stderr)
        return 1
    where = redact.one_line(redact.redact(str(target.expanduser().resolve())))
    if not moved and not skipped:
        print("  No archived session folders left to move.")
    _report_files(moved, skipped, f"({ui.fmt_bytes(sum(n for _s, n in moved))}) to {where}")
    if moved:
        freed = ("Same disk as ~/.copilot, so free space is unchanged."
                 if same_disk(target) else "That space is free on this disk again.")
        print(f"  {ui.DIM}{freed}\n  Restoring a session moves its files back.{ui.RST}")
    return 0


def _archived_rows() -> list[tuple]:
    rows = _all_rows()
    marked = _archived(rows)
    return _with_assets(_visible([r for r in rows if r[0] in marked], True))


def cmd_archived(output: Path | None = None, move: Path | None = None) -> int | bool:
    """Browse archived sessions, or save them to a new ZIP with `output`."""
    if move is not None:
        return cmd_move_files(move)
    if output is not None:
        try:
            target, count = archive.write([r[0] for r in _archived_rows()], output)
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(f"error: {redact.one_line(redact.redact(str(exc)))}", file=sys.stderr)
            return 1
        if count:
            print(f"  Saved {_sessions(count)} to "
                  f"{redact.one_line(redact.redact(str(target)))}")
        else:
            print("  No archived sessions to save.")
        return 0

    def read() -> tuple[list[tuple], str]:
        found = _archived_rows()
        return found, f"Archived · {_sessions(len(found))} · a restores"

    rows, title = read()
    if not rows:
        text = ("\n  No archived sessions. Press a on a row in any listing, or "
                "run 'cs archive --older-than 6m'.\n\n")
        if _HOME_ACTIVE:
            return _page(text)
        print(text, end="")
        return False
    if sys.stdin.isatty() and sys.stdout.isatty():
        return globals()["_interactive_listing"](rows, title, show_all=True, reload=read)
    globals()["_render_listing"](rows, title.removesuffix(" · a restores"), show_all=True)
    _note("cs unarchive <ref> restores one · cs unarchive --all restores all · "
          "cs archived --zip <file> saves a copy",
          min(shutil.get_terminal_size().columns, 96))
    print()
    return False


def cmd_note(ref: str, text: str | None) -> None:
    """Set a note on a session, or print the current one when text is None."""
    session_id = _require_session(ref)
    if text is None:
        note = ui.annotation(session_id)["note"]
        if note:
            print(f"  {session_id[:8]}  {redact.one_line(redact.redact(note))}")
        else:
            print(f"  {ui.DIM}no note on {session_id[:8]}{ui.RST}")
        return
    if not ui.set_note(session_id, text):
        print("error: could not write settings", file=sys.stderr)
        sys.exit(1)
    if text.strip():
        print(f"  note set on {session_id[:8]}")
    else:
        print(f"  note cleared on {session_id[:8]}")


def cmd_tag(ref: str, tag: str) -> None:
    session_id = _require_session(ref)
    if not tag.strip():
        print("error: missing tag — usage: cs tag <ref> <tag>", file=sys.stderr)
        sys.exit(1)
    if not ui.add_tag(session_id, tag):
        print("error: could not write settings", file=sys.stderr)
        sys.exit(1)
    print(f"  tagged {session_id[:8]}  #{tag.strip()}")


def cmd_untag(ref: str, tag: str) -> None:
    session_id = _require_session(ref)
    if not tag.strip():
        print("error: missing tag — usage: cs untag <ref> <tag>", file=sys.stderr)
        sys.exit(1)
    if not ui.remove_tag(session_id, tag):
        print("error: could not write settings", file=sys.stderr)
        sys.exit(1)
    print(f"  untagged {session_id[:8]}  #{tag.strip()}")


def _today_nano() -> int:
    """Spend in the last 24 hours — same window standup uses for days=1."""
    conn = db.connect()
    try:
        totals = db.cost_totals(conn, 1)
    finally:
        conn.close()
    return int(totals.get("nano_aiu", 0) or 0) if totals else 0


def budget_check() -> int:
    """One line for a hook or a script, and an exit code: 1 over budget, else 0.

    Over means strictly over — spending exactly the limit is still within it.
    No budget set is never over.
    """
    limit = ui.daily_budget_aiu()
    spent = _today_nano() / 1e9
    if limit is None:
        print(f"budget: none set · {spent:,.2f} AIU in the last 24 hours")
        return 0
    over = spent > limit
    print(f"budget: {spent:,.2f} / {limit:g} AIU in the last 24 hours · "
          f"{'over by ' + format(spent - limit, ',.2f') if over else 'within'}")
    return 1 if over else 0


def cmd_budget_view() -> bool:
    """The home screen's Budget row: today against the limit, as a page."""
    import shutil

    inner = min(shutil.get_terminal_size().columns, 96) - 4
    return _page("\n" + ui.rule(inner, "Budget · last 24 hours") + "\n"
                 + _capture(lambda: cmd_budget(None)) + "\n\n"
                 + "\n".join(f"  {ui.DIM}{line}{ui.RST}" for line in (
                     "←/→ on the home row changes the limit.",
                     "For hooks and scripts: cs budget --check")) + "\n")


def cmd_budget(arg: str | None) -> None:
    """Show, set, or clear the daily AIU budget."""
    if arg is None:
        limit = ui.daily_budget_aiu()
        spent_nano = _today_nano()
        spent = spent_nano / 1e9
        print()
        if limit is None:
            print(f"  {ui.DIM}No daily budget set.{ui.RST}")
            print(f"  {ui.DIM}Set one with 'cs budget <aiu>'.{ui.RST}")
            print(f"  spent last 24h  {ui.fmt_aiu(spent_nano)} AIU")
        else:
            colour = ui.budget_colour(spent, limit)
            line = (f"  {colour}{spent:,.2f} / {limit:g} AIU{ui.RST}  "
                    f"{ui.DIM}· last 24 hours{ui.RST}")
            print(line)
            ratio = spent / limit if limit else 0
            if ratio > 1.0:
                print(f"  {ui.ROSE}over budget by {spent - limit:,.2f} AIU{ui.RST}")
            elif ratio >= 0.7:
                print(f"  {ui.AMBER}{ratio:.0%} of daily budget{ui.RST}")
        print()
        return

    if arg.lower() in ("clear", "none", "off"):
        if not ui.set_daily_budget(None):
            print("error: could not write settings", file=sys.stderr)
            sys.exit(1)
        print("  daily budget cleared")
        return

    try:
        value = float(arg)
    except ValueError:
        print(f"error: budget wants a number of AIU (or 'clear'), not '{arg}'",
              file=sys.stderr)
        sys.exit(1)
    if value < 0:
        print("error: budget cannot be negative", file=sys.stderr)
        sys.exit(1)
    if not ui.set_daily_budget(value if value > 0 else None):
        print("error: could not write settings", file=sys.stderr)
        sys.exit(1)
    if value > 0:
        print(f"  daily budget set to {value:g} AIU")
    else:
        print("  daily budget cleared")



