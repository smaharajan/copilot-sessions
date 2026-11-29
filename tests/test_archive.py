"""Archiving hides finished sessions from the working views and deletes nothing."""

from __future__ import annotations

import curses
import os
import sqlite3
import sys
import tempfile
from contextlib import closing, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from support import Screen, StoreTest, _Tty, _write_events

from cs import archive, cli, db, ui

_TITLE = "Build Three.js portal"


def _stamp(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S")


class _ArchiveBase(StoreTest):
    def setUp(self):
        super().setUp()
        self.store = Path(self._tmp.name) / "session-store.db"
        destination = tempfile.TemporaryDirectory()
        self.addCleanup(destination.cleanup)
        self.output = Path(destination.name) / "archive.zip"

    def _add(self, sid: str, summary: str, days_ago: float) -> None:
        when = _stamp(days_ago)
        with closing(sqlite3.connect(self.store)) as conn, conn:
            conn.execute("INSERT INTO sessions (id, cwd, summary, created_at, updated_at) "
                         "VALUES (?, ?, ?, ?, ?)", (sid, f"/tmp/{sid}", summary, when, when))
            conn.execute("INSERT INTO turns (session_id, turn_index, user_message, "
                         "assistant_response, timestamp) VALUES (?, 0, ?, 'done', ?)",
                         (sid, f"{summary} request", when))


class ArchiveTest(_ArchiveBase):
    def test_archive_hides_from_recent_and_keeps_every_other_way_in(self):
        # A second, live session: a listing of only archived rows is not labelled.
        self._add("sess-live", "Tune the release pipeline", 1)
        store = self.store.read_bytes()
        code, out = self._run("archive", "sess-alpha")
        self.assertEqual(code, 0, out)
        self.assertIn("Archived 1 session", out)
        self.assertIn("cs unarchive sess-alpha", out)

        self.assertNotIn("sess-alpha", self._run("recent", "--csv")[1])
        recent = self._run("recent")[1]
        self.assertNotIn(_TITLE, recent)
        self.assertIn("1 archived", recent)
        self.assertIn("sess-alpha", self._run("all", "--csv")[1])
        listing = self._run("all")[1]
        self.assertIn(f"{_TITLE} (archived)", listing)
        self.assertIn("1 archived: hidden from Recent", listing)
        self.assertNotIn("Tune the release pipeline (archived)", listing)
        self.assertIn("sess-alpha", self._run("search", "portal", "--csv")[1])
        self.assertIn(_TITLE, self._run("show", "sess-alpha")[1])
        self.assertIn(_TITLE, self._run("archived")[1])
        self.assertEqual(self.store.read_bytes(), store)

        code, out = self._run("unarchive", "sess-alpha")
        self.assertEqual(code, 0, out)
        self.assertIn("sess-alpha", self._run("recent", "--csv")[1])
        self.assertIn("No archived sessions", self._run("archived")[1])

    def test_a_session_you_return_to_leaves_the_archive(self):
        self._add("sess-later", "Later work", 3)
        self._run("archive", "sess-later")
        self.assertNotIn("sess-later", self._run("recent", "--csv")[1])
        with closing(sqlite3.connect(self.store)) as conn, conn:
            conn.execute("INSERT INTO turns (session_id, turn_index, user_message, timestamp) "
                         "VALUES ('sess-later', 1, 'back again', ?)", (_stamp(0),))
        self.assertIn("sess-later", self._run("recent", "--csv")[1])
        self.assertIn("No archived sessions", self._run("archived")[1])

    def test_older_than_previews_then_archives_idle_unpinned_finished_sessions(self):
        self._add("sess-old", "Old idle work", 400)
        self._add("sess-kept", "Pinned old work", 400)
        self._add("sess-busy", "Running old work", 400)
        ui.pin_session("sess-kept")
        settings = ui.settings_path().read_bytes()

        with patch.object(db, "running_sessions", return_value=[("sess-busy", 1)]):
            code, preview = self._run("archive", "--older-than", "6m")
            self.assertEqual(code, 0, preview)
            self.assertIn("Old idle work", preview)
            for absent in ("Pinned old work", "Running old work", _TITLE):
                self.assertNotIn(absent, preview)
            self.assertIn("--yes", preview)
            self.assertEqual(ui.settings_path().read_bytes(), settings)

            code, out = self._run("archive", "--older-than", "6m", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("Archived 1 session", out)
        archived = self._run("archived")[1]
        self.assertIn("Old idle work", archived)
        self.assertNotIn("Pinned old work", archived)

        code, out = self._run("unarchive", "--all")
        self.assertEqual(code, 0, out)
        self.assertIn("Restored 1 session", out)
        self.assertIn("No archived sessions", self._run("archived")[1])

    def test_bad_requests_change_nothing(self):
        for args in (("archive",), ("archive", "--older-than", "6x"),
                     ("archive", "no-such-session"), ("unarchive",)):
            with self.subTest(args=args):
                self.assertNotEqual(self._run_err(*args)[0], 0)
        self.assertEqual(ui.archived_map(), {})

    def test_calendar_cutoff_clamps_month_ends_and_leap_days(self):
        self.assertEqual(archive.cutoff("6m", date(2024, 8, 31)), "2024-02-29")
        self.assertEqual(archive.cutoff("3m", date(2024, 5, 31)), "2024-02-29")
        self.assertEqual(archive.cutoff("1y", date(2024, 2, 29)), "2023-02-28")
        self.assertEqual(archive.cutoff("7d", date(2024, 3, 1)), "2024-02-23")
        # A custom cutoff can be a date, archiving what was last active before it.
        self.assertEqual(archive.cutoff("2024-01-31", date(2024, 3, 1)), "2024-01-31")
        for bad in ("2024-02-30", "2024-03-02", "0d", "45"):
            with self.assertRaises(ValueError):
                archive.cutoff(bad, date(2024, 3, 1))

    def test_zip_copies_archived_transcripts_including_log_only_and_masks_them(self):
        token = "ghp_" + "A" * 36  # gitleaks:allow
        with closing(sqlite3.connect(self.store)) as conn, conn:
            conn.execute("UPDATE sessions SET summary = ?, repository = ?, cwd = ? "
                         "WHERE id = 'sess-alpha'",
                         (f"Older {token}", f"acme/{token}", "/tmp/\x1b[2Jfixture\nfolder"))
            conn.execute("UPDATE turns SET assistant_response = ? WHERE id = 1", (token,))
        log = _write_events(self.store.parent, "log-only", [
            {"type": "user.message", "data": {"content": "log-only question"}},
            {"type": "assistant.message", "data": {"content": "log-only answer"}},
        ])
        os.utime(log, (1_600_000_000, 1_600_000_000))
        self._run("archive", "sess-alpha", "log-only")
        code, out = self._run("archived", "--zip", str(self.output))
        self.assertEqual(code, 0, out)
        self.assertIn("Saved 2 sessions", out)
        with ZipFile(self.output) as bundle:
            contents = b"\n".join(bundle.read(name) for name in bundle.namelist())
        self.assertIn(b"log-only answer", contents)
        self.assertIn(b"[redacted:github-token]", contents)
        self.assertNotIn(token.encode(), contents)
        self.assertNotIn(b"[2J", contents)

    def test_zip_refuses_existing_files_and_the_store_and_leaves_no_partial(self):
        code, out = self._run("archived", "--zip", str(self.output))
        self.assertEqual(code, 0, out)
        self.assertFalse(self.output.exists())

        self._run("archive", "sess-alpha")
        self.output.write_bytes(b"previous archive")
        alias = self.output.parent / "alias"
        alias.symlink_to(self.store.parent, target_is_directory=True)
        for path in (self.output, self.store.parent / "inside.zip", alias / "inside.zip"):
            with self.subTest(path=path.name):
                code, error = self._run_err("archived", "--zip", str(path))
                self.assertEqual(code, 1)
                self.assertIn("error:", error)
        self.assertEqual(self.output.read_bytes(), b"previous archive")
        self.assertFalse((self.store.parent / "inside.zip").exists())

        fresh = self.output.parent / "fresh.zip"
        with patch.object(archive, "_markdown", side_effect=OSError("unreadable transcript")):
            code, error = self._run_err("archived", "--zip", str(fresh))
        self.assertEqual(code, 1)
        self.assertIn("unreadable transcript", error)
        self.assertEqual(sorted(p.name for p in self.output.parent.iterdir()),
                         ["alias", "archive.zip"])

    def test_resume_line_and_next_up_skip_archived_sessions(self):
        ui.pin_session("sess-alpha")
        self.assertIn(_TITLE, self._run("next")[1])
        self._run("archive", "sess-alpha")
        self.assertIsNone(cli._home_last())
        self.assertNotIn(_TITLE, self._run("next")[1])
        # Pins still list it: archiving never hides what you asked to keep.
        self.assertIn(_TITLE, self._run("pins")[1])


class ArchiveScreenTest(_ArchiveBase):
    def _drive(self, command, *screens):
        queue = iter(screens)

        def draw(view, *args):
            return view(next(queue), *args)

        with patch.object(cli, "_curses_wrapper", side_effect=draw), \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(cli, "_pause", return_value=True), \
                redirect_stdout(_Tty()):
            command()

    def test_a_archives_the_row_and_u_brings_it_back(self):
        self._add("sess-other", "Other work", 1)
        listing = Screen([ord("a"), ord("u"), ord("a"), ord("q")])
        self._drive(lambda: cli.cmd_recent(7), listing)

        def shown(frame):
            return any(_TITLE in text for text in frame.values())

        footers = [" ".join(frame.values()) for frame in listing.frames]
        self.assertTrue(shown(listing.frames[0]))
        archived_at = next(i for i, text in enumerate(footers) if "u undo" in text)
        self.assertFalse(shown(listing.frames[archived_at]))
        self.assertTrue(any(shown(f) for f in listing.frames[archived_at + 1:]))
        self.assertEqual(list(ui.archived_map()), ["sess-alpha"])

        def number(frame):
            y = next(y for (y, _x), text in frame.items() if _TITLE in text)
            return frame[(y, 0)].split()[0]

        restored = next(f for f in listing.frames[archived_at + 1:] if shown(f))
        self.assertEqual(number(restored), number(listing.frames[0]))

    def test_all_sessions_marks_archived_rows_and_a_restores(self):
        self._run("archive", "sess-alpha")
        listing = Screen([ord("a"), ord("q")])
        self._drive(lambda: cli.cmd_recent(0, show_all=True), listing)
        self.assertTrue(any("archived" in text for text in listing.frames[0].values()))
        self.assertEqual(ui.archived_map(), {})

    def test_an_empty_row_explains_itself_instead_of_opening(self):
        from cs.cli.today import _pick

        screen = Screen([curses.KEY_ENTER, ord("2"), curses.KEY_ENTER])
        rows = [("Browse archived", "0 sessions", "Nothing archived yet", False),
                ("Archive idle over 6 months", "1 session", "you confirm first", True)]
        self.assertEqual(_pick(screen, "Archive", rows, subtitle="1 in view"), 1)
        self.assertIn(" Nothing archived yet ", screen.frames[1].values())
        self.assertIn("1 in view", " ".join(screen.frames[0].values()))

    def _old_with_files(self):
        self._add("sess-old", "Old idle work", 400)
        folder = self.store.parent / "session-state" / "sess-old"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "events.jsonl").write_bytes(b"x" * 3000)

    def test_home_archive_custom_lists_months_to_pick(self):
        self._old_with_files()
        home = Screen([*map(ord, "archive"), curses.KEY_ENTER])
        # Row 6 is Custom window, after Browse and the four presets.
        menu = Screen([ord("6"), curses.KEY_ENTER])
        # Row 0 picks an exact day; row 1 is the start of this month.
        months = Screen([curses.KEY_DOWN, curses.KEY_ENTER])
        ask = Screen([curses.KEY_ENTER])
        self._drive(cli.cmd_home, home, menu, months, ask, Screen([ord("q")]))
        first = datetime.now(timezone.utc).date().replace(day=1)
        shown = " ".join(months.frame.values())
        self.assertIn(f"Before 1 {first:%b %Y}", shown)
        self.assertIn("Exact day", shown)
        self.assertIn("3.0 KB", shown)
        self.assertIn("sess-old", ui.archived_map())

    def test_home_archive_custom_steps_to_an_exact_day(self):
        self._old_with_files()
        home = Screen([*map(ord, "archive"), curses.KEY_ENTER])
        menu = Screen([ord("6"), curses.KEY_ENTER])
        months = Screen([curses.KEY_ENTER])
        # Days cannot pass today; then two months back leaves only the old one.
        day = Screen([*[curses.KEY_RIGHT] * 40, curses.KEY_DOWN, curses.KEY_DOWN,
                      curses.KEY_ENTER])
        ask = Screen([curses.KEY_ENTER])
        self._drive(cli.cmd_home, home, menu, months, day, ask, Screen([ord("q")]))
        today = datetime.now(timezone.utc).date()
        self.assertIn(f"{today.day} {today:%b %Y}", " ".join(day.frames[40].values()))
        shown = " ".join(day.frame.values())
        self.assertIn("1 session", shown)
        self.assertIn("3.0 KB", shown)
        self.assertEqual(list(ui.archived_map()), ["sess-old"])

    def test_home_archive_previews_then_archives_older_sessions(self):
        self._add("sess-old", "Old idle work", 400)
        for confirm in (False, True):
            with self.subTest(confirm=confirm):
                home = Screen([*map(ord, "archive"), curses.KEY_ENTER])
                # Browse, then 1 year, then 6 months.
                menu = Screen([curses.KEY_DOWN, curses.KEY_DOWN, curses.KEY_ENTER])
                ask = Screen([curses.KEY_ENTER] if confirm else [27])
                # Cancelling goes back to the Archive menu, then Esc leaves it.
                back = [] if confirm else [Screen([27])]
                self._drive(cli.cmd_home, home, menu, ask, *back, Screen([ord("q")]))
                self.assertTrue(any("1 session" in text for text in menu.frame.values()))
                # What the highlighted choice would hide: its turns, credits and repos.
                self.assertTrue(any("1 turn · no credits · 1 repo/dir" in text
                                    for text in menu.frame.values()))
                self.assertTrue(any("1 turn · no credits · 1 repo/dir" in text
                                    for text in ask.frames[0].values()))
                self.assertEqual(list(ui.archived_map()), ["sess-old"] if confirm else [])
