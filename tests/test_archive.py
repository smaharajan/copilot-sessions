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

from cs import archive, cli, db, events, ui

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

    def test_moved_log_only_session_stays_in_all_and_archived(self):
        state = self.store.parent / "session-state"
        _write_events(self.store.parent, "sess-log", [
            {"type": "user.message", "data": {"content": "log only"}}])
        target = self.output.parent / "moved"
        self._run("archive", "sess-log")
        code, out = self._run("archived", "--move-files", str(target))
        self.assertEqual(code, 0, out)
        self.assertFalse((state / "sess-log").exists())
        self.assertIn("sess-log", self._run("all", "--csv")[1])
        self.assertIn("Archived · 1 session", self._run("archived")[1])

    def test_moving_files_frees_copilot_home_and_restore_brings_them_back(self):
        self._add("sess-old", "Old idle work", 400)
        state = self.store.parent / "session-state"
        folder = state / "sess-old"
        (folder / "files").mkdir(parents=True)
        (folder / "files" / "big.bin").write_bytes(b"x" * 5000)
        (folder / "workspace.yaml").write_text("name: Renamed old work\nuser_named: true\n")
        _write_events(self.store.parent, "sess-old", [
            {"type": "user.message", "data": {"content": "old question"}}])
        (state / "sess-live").mkdir()
        target = self.output.parent / "moved"

        # Only archived sessions move.
        self.assertEqual(self._run("archived", "--move-files", str(target))[0], 0)
        self.assertFalse(target.exists() and any(target.iterdir()))
        self._run("archive", "sess-old")
        code, out = self._run("archived", "--move-files", str(target))
        self.assertEqual(code, 0, out)
        self.assertIn("Moved the files of 1 session", out)
        self.assertFalse(folder.exists())
        self.assertEqual((target / "sess-old" / "files" / "big.bin").stat().st_size, 5000)
        # cs still finds its name and its event log where it went.
        self.assertIn("Renamed old work", self._run("all", "--csv")[1])
        self.assertEqual(events.events_path("sess-old"),
                         target.resolve() / "sess-old" / "events.jsonl")
        # Resuming now would let Copilot make a fresh folder that blocks the
        # restore for good, so it is refused until the files are back.
        with patch("shutil.which", return_value=None):  # never launch a real copilot
            code, out = self._run_err("resume", "sess-old")
        self.assertEqual(code, 1)
        self.assertIn("cs unarchive", out)
        self.assertFalse(folder.exists())

        code, out = self._run("unarchive", "sess-old")
        self.assertEqual(code, 0, out)
        self.assertEqual((folder / "files" / "big.bin").stat().st_size, 5000)
        self.assertFalse((target / "sess-old").exists())
        self.assertEqual(ui.moved_map(), {})

    def test_moving_across_disks_copies_checks_then_removes(self):
        import errno
        import shutil

        state = self.store.parent / "session-state"
        for sid in ("sess-a", "sess-b"):
            (state / sid / "files").mkdir(parents=True)
            (state / sid / "files" / "big.bin").write_bytes(b"x" * 4000)
        rename, copytree = os.rename, shutil.copytree

        def other_disk(src, dest):
            if Path(src).parent == state and Path(dest).parent != state:
                raise OSError(errno.EXDEV, "cross-device link")
            return rename(src, dest)

        def short_copy(src, dest, *args, **kw):
            copytree(src, dest, *args, **kw)
            if Path(dest).name.endswith(".partial"):
                (Path(dest) / "files" / "big.bin").write_bytes(b"x")

        target = self.output.parent / "external"
        with patch("cs.archive.os.rename", other_disk):
            moved, _ = archive.move_files(["sess-a"], target)
            with patch("cs.archive.shutil.copytree", short_copy):
                _, skipped = archive.move_files(["sess-b"], target)
        self.assertEqual(moved, [("sess-a", 4000)])
        self.assertFalse((state / "sess-a").exists())
        self.assertEqual((target / "sess-a" / "files" / "big.bin").stat().st_size, 4000)
        # A copy that does not match leaves the original where it was.
        self.assertIn("did not match", skipped[0][1])
        self.assertEqual((state / "sess-b" / "files" / "big.bin").stat().st_size, 4000)
        self.assertEqual(sorted(p.name for p in target.iterdir()), ["sess-a"])

    def test_cross_disk_check_compares_bytes_and_empty_folders(self):
        import errno
        import shutil

        state = self.store.parent / "session-state"
        (state / "sess-c" / "empty").mkdir(parents=True)
        (state / "sess-c" / "big.bin").write_bytes(b"x" * 4000)
        rename, copytree = os.rename, shutil.copytree

        def other_disk(src, dest):
            if Path(src).parent == state and Path(dest).parent != state:
                raise OSError(errno.EXDEV, "cross-device link")
            return rename(src, dest)

        def flip_a_byte(src, dest, *args, **kw):
            copytree(src, dest, *args, **kw)
            if Path(dest).name.endswith(".partial"):
                (Path(dest) / "big.bin").write_bytes(b"y" + b"x" * 3999)

        def drop_empty(src, dest, *args, **kw):
            copytree(src, dest, *args, **kw)
            if Path(dest).name.endswith(".partial"):
                (Path(dest) / "empty").rmdir()

        target = self.output.parent / "external"
        for bad in (flip_a_byte, drop_empty):
            with self.subTest(bad.__name__), patch("cs.archive.os.rename", other_disk), \
                    patch("cs.archive.shutil.copytree", bad):
                moved, skipped = archive.move_files(["sess-c"], target)
            self.assertEqual(moved, [])
            self.assertIn("did not match", skipped[0][1])
            self.assertEqual((state / "sess-c" / "big.bin").read_bytes(), b"x" * 4000)
            self.assertEqual(list(target.iterdir()), [])

    def test_cross_disk_move_counts_even_if_the_original_will_not_fully_delete(self):
        import errno
        import shutil

        state = self.store.parent / "session-state"
        (state / "sess-d").mkdir(parents=True)
        (state / "sess-d" / "a.bin").write_bytes(b"a" * 100)
        (state / "sess-d" / "b.bin").write_bytes(b"b" * 100)
        rename, rmtree = os.rename, shutil.rmtree

        def other_disk(src, dest):
            if Path(src).parent == state and Path(dest).parent != state:
                raise OSError(errno.EXDEV, "cross-device link")
            return rename(src, dest)

        def stuck(path, *args, **kw):
            if Path(path).name == ".sess-d.moved" and Path(path).exists():
                (Path(path) / "a.bin").unlink()  # b.bin will not go
                return None
            return rmtree(path, *args, **kw)

        target = self.output.parent / "external"
        with patch("cs.archive.os.rename", other_disk), \
                patch("cs.archive.shutil.rmtree", stuck):
            moved, skipped = archive.move_files(["sess-d"], target)
        self.assertEqual(moved, [("sess-d", 200)])
        self.assertIn(".sess-d.moved", skipped[0][1])
        # The half-deleted original is out of the live path, so cs reads the copy.
        self.assertFalse((state / "sess-d").exists())
        self.assertEqual(ui.moved_map(), {"sess-d": str(target.resolve())})
        self.assertEqual(db.state_dir("sess-d"), target.resolve() / "sess-d")
        self.assertEqual((target / "sess-d" / "b.bin").read_bytes(), b"b" * 100)

    def test_a_move_is_recorded_before_it_happens_so_nothing_is_orphaned(self):
        state = self.store.parent / "session-state"
        for sid in ("sess-a", "sess-b"):
            (state / sid).mkdir(parents=True)
            (state / sid / "events.jsonl").write_text("{}\n")
        target = (self.output.parent / "moved").resolve()

        # Settings cannot be written: nothing moves.
        with patch("cs.ui._save_settings", return_value=False):
            moved, skipped = archive.move_files(["sess-a", "sess-b"], target)
        self.assertEqual(moved, [])
        self.assertIn("nothing moved", skipped[0][1])
        self.assertTrue((state / "sess-a").is_dir())
        self.assertEqual(ui.moved_map(), {})

        # Interrupted right after the first folder moves: cs still finds it.
        real_move = archive._move

        def crash_after_move(src, dest):
            real_move(src, dest)
            raise KeyboardInterrupt

        with patch("cs.archive._move", crash_after_move), self.assertRaises(KeyboardInterrupt):
            archive.move_files(["sess-a", "sess-b"], target)
        self.assertFalse((state / "sess-a").exists())
        self.assertEqual(db.state_dir("sess-a"), target / "sess-a")
        self.assertEqual(db.state_dir("sess-b"), state / "sess-b")

        # Restore brings the moved one back and forgets the mark that never moved.
        restored, skipped = archive.restore_files()
        self.assertEqual((restored, skipped), (["sess-a"], []))
        self.assertTrue((state / "sess-a" / "events.jsonl").exists())
        self.assertEqual(ui.moved_map(), {})

    def test_moving_files_refuses_copilot_home_and_running_sessions(self):
        self._add("sess-old", "Old idle work", 400)
        folder = self.store.parent / "session-state" / "sess-old"
        folder.mkdir(parents=True)
        self._run("archive", "sess-old")
        inside = self.store.parent / "elsewhere"
        self.assertNotEqual(self._run_err("archived", "--move-files", str(inside))[0], 0)
        (folder / f"inuse.{os.getpid()}.lock").write_text("")
        code, out = self._run("archived", "--move-files", str(self.output.parent / "m"))
        self.assertIn("in use", out)
        self.assertTrue(folder.exists())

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

    def test_a_restore_only_moves_files_after_settings_save_and_says_why_not(self):
        from cs.cli.listing import _toggle_archive

        row = ("sess-alpha", "2020-01-01")
        ui.archive_sessions({"sess-alpha": "2020-01-01"})
        ui.mark_moved({"sess-alpha": str(self.output.parent / "gone")})
        with patch.object(ui, "unarchive_sessions", return_value=False), \
                patch.object(archive, "restore_files") as restore:
            self.assertEqual(_toggle_archive(row), "could not write settings")
        restore.assert_not_called()

        said = []
        text = _toggle_archive(row, said.append)
        self.assertEqual(said, ["moving files back…"])
        self.assertTrue(text.startswith("files not moved back: not found in"), text)
        self.assertNotIn("files moved back ·", text)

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

    def test_home_archive_moves_files_after_asking_where(self):
        self._old_with_files()
        self._run("archive", "sess-old")
        target = self.output.parent / "files"
        home = Screen([*map(ord, "archive"), curses.KEY_ENTER])
        # Browse, four presets, Custom, Restore all, then Free disk.
        menu = Screen([ord("8"), curses.KEY_ENTER])
        ask = Screen([*[127] * 40, *map(ord, str(target)), curses.KEY_ENTER])
        confirm = Screen([curses.KEY_ENTER])
        self._drive(cli.cmd_home, home, menu, ask, confirm, Screen([ord("q")]))
        self.assertIn("Free disk", " ".join(menu.frames[0].values()))
        self.assertIn("~/cs-archive-files", " ".join(ask.frames[0].values()))
        self.assertIn("3.0 KB", " ".join(confirm.frame.values()))
        self.assertEqual((target / "sess-old" / "events.jsonl").stat().st_size, 3000)
        self.assertFalse((self.store.parent / "session-state" / "sess-old").exists())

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
