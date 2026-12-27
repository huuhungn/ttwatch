import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ["TDK_DATA_DIR"])
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _fresh_db(name):
    """Point db at an empty folder private to the test and initialise it."""
    import db as dbmod

    # A separate folder per test: db connections are not closed immediately, so Windows cannot delete the old DB.
    data = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=DATA))
    dbmod.DB_PATH = data / "data.db"
    dbmod.init()
    return dbmod


def _make_scraper():
    """A Scraper with a real queue and lock, but no background threads and no browser."""
    import pacing
    from scraper import Scraper

    scraper = Scraper.__new__(Scraper)
    scraper.jobs = queue.Queue()
    scraper.pending = {}
    scraper.current = None
    scraper.lock = threading.Lock()
    scraper._pw = None
    scraper._ctx = None
    scraper._ctx_visible = None
    scraper._captcha_gave_up = 0.0
    scraper._flags = set()
    scraper._unsaved = {}
    scraper.pacer = pacing.Pacer(pace=lambda: "normal")
    scraper.RETRY_DELAYS = (0, 0)
    return scraper


def _wait_until(condition, timeout=10):
    deadline = timeout
    while deadline > 0:
        if condition():
            return True
        threading.Event().wait(0.02)
        deadline -= 0.02
    return condition()


def _run_worker(scraper, condition):
    """Run the real _run loop (skipping the 1.5 s pause) until the condition holds."""
    with mock.patch("time.sleep", lambda seconds: None):
        threading.Thread(target=scraper._run, daemon=True).start()
        return _wait_until(lambda: condition() and scraper.current is None)


def _video(video_id, create_time=100, play=1, **extra):
    row = {
        "id": video_id, "description": "", "create_time": create_time, "duration": 5, "cover": "",
        "play": play, "digg": 0, "comment": 0, "share": 0, "collect": 0, "music": "", "is_ad": 0,
    }
    row.update(extra)
    return row


class ParseInputTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from scraper import parse_input

        cls.parse_input = staticmethod(parse_input)

    def test_username_url_and_junk(self):
        found, invalid = self.parse_input("@Demo.User, https://www.tiktok.com/@Other_1\nnope!")
        self.assertEqual(found, ["demo.user", "other_1"])
        self.assertEqual(invalid, ["nope!"])

    def test_dedupes_same_channel(self):
        found, invalid = self.parse_input("demo.user @demo.user")
        self.assertEqual(found, ["demo.user"])
        self.assertEqual(invalid, [])

    def test_wrapped_and_trailing_punctuation(self):
        found, invalid = self.parse_input('(@Demo.User) "@other_1" @third! (https://www.tiktok.com/@Fourth_4).')
        self.assertEqual(found, ["demo.user", "other_1", "third", "fourth_4"])
        self.assertEqual(invalid, [])

    def test_uppercase_url(self):
        found, invalid = self.parse_input("HTTPS://WWW.TIKTOK.COM/@Demo.User")
        self.assertEqual(found, ["demo.user"])
        self.assertEqual(invalid, [])

    def test_zero_width_and_fullwidth_at(self):
        found, invalid = self.parse_input("@demo​.user ＠Other_1 ​third")
        self.assertEqual(found, ["demo.user", "other_1", "third"])
        self.assertEqual(invalid, [])

    def test_dedupes_across_noisy_forms(self):
        text = 'demo.user (@Demo.User) "@demo.user" @demo.user! ＠demo​.user HTTPS://WWW.TIKTOK.COM/@DEMO.USER'
        self.assertEqual(self.parse_input(text), (["demo.user"], []))

    def test_invalid_stays_invalid(self):
        found, invalid = self.parse_input("nope! (x) @a$b")
        self.assertEqual(found, [])
        self.assertEqual(invalid, ["nope!", "(x)", "@a$b"])

    def test_empty(self):
        self.assertEqual(self.parse_input("  \n,"), ([], []))


class DbTest(unittest.TestCase):
    def test_tables_and_channel_roundtrip(self):
        import sqlite3

        db = _fresh_db("schema")
        added, existed = db.add_channels(["demo_user", "demo_user"])
        self.assertEqual(added, ["demo_user"])
        self.assertEqual(existed, ["demo_user"])
        db.save_channel_info("demo_user", {"followers": 10, "likes": 2, "video_count": 1})
        db.finish_scan("demo_user", [_video("v1", play=100)], full=True)
        db.save_channel_info("demo_user", {"followers": 12, "likes": 3})
        db.finish_scan("demo_user", [_video("v1", play=130)], full=False)
        row = next(item for item in db.list_channels() if item["username"] == "demo_user")
        self.assertEqual(row["total_views"], 130)
        self.assertEqual(row["d_followers"], 2)
        self.assertEqual(row["d_views"], 30)
        self.assertIsNotNone(row["prev_ts"])
        names = [
            r[0]
            for r in sqlite3.connect(db.DB_PATH).execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        self.assertEqual(names, ["alerts", "channels", "settings", "snapshots", "videos"])
        # A later update of the same video keeps the previous view count so the increase can be computed.
        self.assertEqual(db.list_videos("demo_user")[0]["prev_play"], 100)

    def test_keys_are_case_insensitive_and_unique_id_keeps_case(self):
        db = _fresh_db("case")
        db.add_channels(["Demo.User"])
        self.assertTrue(db.channel_exists("demo.user"))
        self.assertEqual(db.get_channel("DEMO.user")["unique_id"], "Demo.User")
        self.assertEqual(db.add_channels(["demo.USER"]), ([], ["demo.USER"]))
        db.delete_channels(["DEMO.USER"])
        self.assertIsNone(db.get_channel("demo.user"))

    def test_channels_list_in_added_order(self):
        db = _fresh_db("order")
        db.add_channels(["first", "second", "third"])
        self.assertEqual([c["username"] for c in db.list_channels()], ["first", "second", "third"])

    def test_engagement_rate_is_percent_and_includes_saves(self):
        db = _fresh_db("er")
        db.add_channels(["demo"])
        db.finish_scan("demo", [_video("a", play=1000, digg=40, comment=5, share=3, collect=2)], full=False)
        row = db.list_channels()[0]
        self.assertEqual(row["er"], 5.0)
        self.assertEqual(row["avg_views"], 1000)
        self.assertEqual(row["top_views"], 1000)

    def test_channel_without_videos_has_no_aggregates(self):
        db = _fresh_db("empty")
        db.add_channels(["demo"])
        row = db.list_channels()[0]
        self.assertEqual(row["scanned"], 0)
        self.assertIsNone(row["total_views"])
        self.assertIsNone(row["avg_views"])
        self.assertIsNone(row["er"])
        self.assertIsNone(row["d_followers"])

    def test_snapshot_total_views_counts_every_stored_video(self):
        db = _fresh_db("snapshot")
        db.add_channels(["demo"])
        db.finish_scan("demo", [_video("a", play=100), _video("b", play=50)], full=False)
        # A quick scan sees only one video, but total views still cover the whole channel.
        db.finish_scan("demo", [_video("a", play=120)], full=False)
        row = db.list_channels()[0]
        self.assertEqual(row["total_views"], 170)
        self.assertEqual(row["d_views"], 20)

    def test_full_scan_drops_videos_that_disappeared(self):
        db = _fresh_db("full")
        db.add_channels(["demo"])
        db.finish_scan("demo", [_video("a"), _video("gone")], full=False)
        db.finish_scan("demo", [_video("a")], full=False)
        self.assertEqual({v["id"] for v in db.list_videos("demo")}, {"a", "gone"})
        self.assertIsNone(db.get_channel("demo")["full_scan_at"])
        db.finish_scan("demo", [_video("a")], full=True)
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["a"])
        self.assertIsNotNone(db.get_channel("demo")["full_scan_at"])

    def test_settings_ignore_unknown_keys(self):
        db = _fresh_db("settings")
        db.set_settings({"show_browser": 1, "auto_refresh_minutes": "15", "bogus": "x"})
        got = db.get_settings()
        self.assertEqual((got["show_browser"], got["auto_refresh_minutes"]), ("1", "15"))
        self.assertNotIn("bogus", got)

    def test_interrupted_jobs_become_errors_on_start(self):
        db = _fresh_db("interrupted")
        db.add_channels(["demo"])
        db.set_status("demo", "running")
        db.init()
        channel = db.get_channel("demo")
        self.assertEqual(channel["status"], "error")
        self.assertIn("Bị dừng giữa chừng", channel["message"])

    def test_old_database_gets_new_columns(self):
        import sqlite3

        import db as dbmod

        data = Path(tempfile.mkdtemp(prefix="migrate-", dir=DATA))
        path = data / "data.db"
        old = sqlite3.connect(path)
        legacy_schema = dbmod.SCHEMA.replace(
            ",\n    last_scan_at INTEGER,\n    last_scan_label TEXT DEFAULT ''", ""
        )
        self.assertNotIn("last_scan_at", legacy_schema)
        old.executescript(legacy_schema)
        old.execute("INSERT INTO channels(username) VALUES('legacy')")
        old.commit()
        old.close()
        dbmod.DB_PATH = path
        dbmod.init()
        dbmod.init()
        columns = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(channels)")}
        self.assertTrue({"last_scan_at", "last_scan_label"} <= columns)
        self.assertEqual(dbmod.get_channel("legacy")["username"], "legacy")


class SchemaVersionTest(unittest.TestCase):
    def test_connection_is_closed_so_directory_can_be_removed(self):
        db = _fresh_db("closed")
        db.add_channels(["demo"])
        db.list_channels()
        db.get_settings()
        shutil.rmtree(db.DB_PATH.parent)  # on Windows this raises PermissionError if a connection is still open

    def test_new_and_legacy_databases_reach_the_same_version(self):
        import sqlite3

        db = _fresh_db("version-new")
        with db._conn() as c:
            self.assertEqual(db.schema_version(c), db.SCHEMA_VERSION)
        db.init()
        with db._conn() as c:
            self.assertEqual(db.schema_version(c), db.SCHEMA_VERSION)

        legacy = Path(tempfile.mkdtemp(prefix="version-legacy-", dir=DATA)) / "data.db"
        old = sqlite3.connect(legacy)
        old.executescript(db.SCHEMA.replace(
            ",\n    last_scan_at INTEGER,\n    last_scan_label TEXT DEFAULT ''", ""))
        old.execute("INSERT INTO channels(username) VALUES('legacy')")
        old.commit()
        self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 0)
        old.close()
        db.DB_PATH = legacy
        db.init()
        with db._conn() as c:
            self.assertEqual(db.schema_version(c), db.SCHEMA_VERSION)
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("alerts", tables)
        self.assertEqual(db.get_channel("legacy")["username"], "legacy")

    def test_migrating_an_old_database_makes_a_backup_first(self):
        import sqlite3

        db = _fresh_db("backup-premigrate")
        with db._conn() as c:
            c.execute("PRAGMA user_version=0")
        db.add_channels(["keep_me"])
        before = len(db.list_backups())
        db.init()
        backups = db.list_backups()
        self.assertEqual(len(backups), before + 1)
        self.assertIn("-v0", backups[0].name)
        copy = sqlite3.connect(backups[0])
        try:
            self.assertEqual(copy.execute("SELECT username FROM channels").fetchall(), [("keep_me",)])
        finally:
            copy.close()

    def test_daily_backup_and_rotation(self):
        import os
        import time

        db = _fresh_db("backup-daily")
        db.add_channels(["demo"])
        db.init()  # a DB exists and there is no backup yet: create one
        self.assertEqual(len(db.list_backups()), 1)
        db.init()  # just backed up: do not create another
        self.assertEqual(len(db.list_backups()), 1)
        for i in range(10):
            path = db.backup_now(f"t{i}")
            self.assertIsNotNone(path)
            os.utime(path, (time.time() - 100 + i, time.time() - 100 + i))
        self.assertEqual(len(db.list_backups()), db.BACKUP_KEEP)

    def test_failed_backups_do_not_push_good_ones_out(self):
        import sqlite3

        db = _fresh_db("backup-full-disk")
        db.add_channels(["demo"])
        good = [db.backup_now(f"good{i}") for i in range(db.BACKUP_KEEP)]
        connect = sqlite3.connect

        def full_disk(path, *args, **kwargs):
            c = connect(path, *args, **kwargs)
            if "backups" in str(path):
                c.execute("PRAGMA max_page_count=2")   # SQLite then answers "database or disk is full"
            return c

        with mock.patch.object(db.sqlite3, "connect", full_disk):
            for i in range(db.BACKUP_KEEP):
                self.assertIsNone(db.backup_now(f"zz{i}"))
        self.assertEqual({p.name for p in db.backup_dir().iterdir()}, {p.name for p in good})
        # An empty file left by an older version is not a copy either.
        (db.backup_dir() / "data-29990101-000000.db").touch()
        self.assertEqual(set(db.list_backups()), set(good))
        self.assertIsNotNone(db.backup_now())
        self.assertEqual(len(set(db.list_backups()) & set(good)), db.BACKUP_KEEP - 1)

    def test_backup_after_the_tool_was_closed_in_the_middle_of_one(self):
        import sqlite3

        db = _fresh_db("backup-killed")
        db.add_channels(["demo"])
        db.backup_dir().mkdir()
        partial = db.backup_dir() / "partial.tmp"
        # What a killed process leaves: a half-written file with its journal.
        half = sqlite3.connect(db.DB_PATH.parent / "half.db")
        half.execute("CREATE TABLE junk(x)")
        half.commit()
        half.execute("PRAGMA cache_size=1")
        half.executemany("INSERT INTO junk VALUES(?)", [("x" * 4000,)] * 50)
        for suffix in ("", "-journal"):
            shutil.copy(f"{db.DB_PATH.parent / 'half.db'}{suffix}", f"{partial}{suffix}")
        half.close()
        self.assertEqual(db.list_backups(), [])
        for leftover in ("journal", "garbage"):
            with self.subTest(leftover):
                path = db.backup_now(leftover)
                copy = sqlite3.connect(path)
                self.assertEqual(copy.execute("SELECT username FROM channels").fetchall(), [("demo",)])
                self.assertEqual(copy.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                copy.close()
                self.assertEqual([p.name for p in db.backup_dir().iterdir() if "partial" in p.name], [])
            partial.write_text("half a file" * 1000, encoding="utf-8")

    def test_backup_gives_up_when_another_program_locks_the_database(self):
        import sqlite3

        db = _fresh_db("backup-locked")
        self.assertIsNone(db._give_up_when_busy(0)(sqlite3.SQLITE_DONE, 0, 1))   # a slow copy that ends is kept
        connect, give_up = sqlite3.connect, db._give_up_when_busy
        other = connect(db.DB_PATH, isolation_level=None)
        other.execute("PRAGMA journal_mode=DELETE")
        other.execute("BEGIN EXCLUSIVE")
        done = []
        with mock.patch.object(db.sqlite3, "connect", lambda path, **kw: connect(path, timeout=0.1, check_same_thread=False)), \
                mock.patch.object(db, "_give_up_when_busy", lambda: give_up(0.5)):
            t = threading.Thread(target=lambda: done.append(db.backup_now()), daemon=True)
            t.start()
            t.join(10)
            other.execute("COMMIT")   # lets a thread that never gives up end
            other.close()
            self.assertEqual(done, [None])
        self.assertEqual(list(db.backup_dir().iterdir()), [])

    def test_backup_with_a_date_in_the_future_does_not_stop_the_daily_one(self):
        db = _fresh_db("backup-future")
        wrong = db.backup_now().replace(db.backup_dir() / "data-29990101-000000.db")
        ahead = time.time() + 300 * 86400
        os.utime(wrong, (ahead, ahead))
        for _ in range(3):
            db.backup_if_due()
        self.assertEqual(len(db.list_backups()), 2)
        # A whole set of them must not push the new copies out.
        for i in range(db.BACKUP_KEEP):
            shutil.copy(wrong, db.backup_dir() / f"data-29990102-00000{i}.db")
        new = [db.backup_now(f"t{i}") for i in range(3)]
        self.assertEqual(len(db.list_backups()), db.BACKUP_KEEP)
        self.assertLessEqual(set(new), set(db.list_backups()))

    def test_backup_failure_does_not_block_startup(self):
        db = _fresh_db("backup-fail")
        db.add_channels(["demo"])
        blocker = db.DB_PATH.parent / "backups"
        blocker.write_text("not a directory", encoding="utf-8")
        self.assertIsNone(db.backup_now())
        db.init()
        self.assertTrue(db.channel_exists("demo"))


class DatabaseErrorTest(unittest.TestCase):
    """The database refuses reads or writes for a while (disk full, file locked by another program)."""

    def setUp(self):
        self.db = _fresh_db("db-error")
        self.db.add_channels(["a", "b", "c"])
        for u in ("a", "b", "c"):
            self.db.set_status(u, "done")
        self.scraper = _make_scraper()
        self.scraper._scrape = lambda key, job: self.db.set_status(key, "done")

    def status(self):
        return {c["username"]: (c["status"], c["message"]) for c in self.db.list_channels()}

    def run_queue(self, error=None, **broken):
        """Run the queued jobs while functions of db raise for one channel; returns the sleeps."""
        import sqlite3

        error = error or sqlite3.OperationalError("database or disk is full")
        slept = []

        def wrap(real, bad):
            def call(key, *args):
                if key in bad:
                    raise error
                return real(key, *args)
            return call

        patches = [mock.patch.object(self.db, name, wrap(getattr(self.db, name), bad)) for name, bad in broken.items()]
        with mock.patch("time.sleep", slept.append):
            for p in patches:
                p.start()
            try:
                threading.Thread(target=self.scraper._run, daemon=True).start()
                self.assertTrue(_wait_until(lambda: self.scraper.last_batch, timeout=5), "the worker stopped")
            finally:
                for p in patches:
                    p.stop()
        return slept

    def tick(self, count=1, clock=None):
        """Let the auto-refresh loop wake up `count` times; `clock` is moved by its sleeps."""
        class Stop(BaseException):
            pass

        ticks = []

        def sleep(seconds):
            if len(ticks) == count:
                raise Stop
            ticks.append(seconds)
            if clock:
                clock[0] += seconds

        with mock.patch("time.sleep", sleep), mock.patch("time.time", (lambda: clock[0]) if clock else time.time), \
                mock.patch("time.monotonic", (lambda: clock[0]) if clock else time.monotonic):
            with self.assertRaises(Stop):
                self.scraper._auto_refresh_loop()

    def test_queue_goes_on_and_the_channel_gets_the_error_later(self):
        for name in ("set_status", "channel_exists", "get_channel"):
            with self.subTest(name):
                self.setUp()
                self.scraper.enqueue(["a", "b", "c"], {"mode": "quick"})
                slept = self.run_queue(**{name: ("a",)})
                self.assertEqual(self.scraper.last_batch["done"], 3)
                self.assertEqual(self.scraper.last_batch["errors"], 1)
                self.assertIsNone(self.scraper.current)
                self.assertGreater(sum(slept), 2 * 2.5 - 1, "no pause between the jobs")
                self.assertEqual({self.status()[u][0] for u in ("b", "c")}, {"done"})
                if name != "set_status":   # the message could be written: no need to wait for the loop
                    self.assertEqual(self.status()["a"][0], "error")
                self.tick()
                self.assertEqual(self.status()["a"], ("error", "Lỗi: database or disk is full"))
                self.assertEqual(self.scraper._unsaved, {})

    def test_unplugged_data_drive_and_unwritable_log_do_not_stop_the_worker(self):
        import errno

        import app

        class FullDisk:
            encoding = "utf-8"

            def write(self, text):
                raise OSError(errno.ENOSPC, "No space left on device")

            def flush(self):
                raise OSError(errno.ENOSPC, "No space left on device")

        self.scraper.enqueue(["a", "b", "c"], {"mode": "quick"})
        log = app._Log(FullDisk())
        self.assertEqual(log.encoding, "utf-8")
        with mock.patch("sys.stderr", log), mock.patch("sys.stdout", log):
            print("x", flush=True)
            self.run_queue(error=FileNotFoundError("D:\\"), set_status=("a",))
        self.assertEqual((self.scraper.last_batch["done"], self.scraper.last_batch["errors"]), (3, 1))
        self.assertEqual({self.status()[u][0] for u in ("b", "c")}, {"done"})
        self.tick()
        self.assertEqual(self.status()["a"][0], "error")

    def test_finished_scan_stays_done_when_only_the_status_cannot_be_read_back(self):
        import sqlite3

        real, calls = self.db.get_channel, []

        def get_channel(key):
            calls.append(key)
            if len(calls) == 2:   # the first call belongs to the scan itself
                raise sqlite3.OperationalError("database is locked")
            return real(key)

        self.scraper.enqueue(["a"], {"mode": "quick"})
        with mock.patch.object(self.db, "get_channel", get_channel):
            self.run_queue()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.status()["a"], ("done", ""))
        self.assertEqual((self.scraper.last_batch["errors"], self.scraper._unsaved), (0, {}))

    def test_incomplete_scan_that_ends_as_done_is_no_failure(self):
        import pacing

        def scrape(key, job):
            self.scraper._flags.add(pacing.BLOCKED)
            self.db.set_status(key, "done", "TikTok stopped")

        self.scraper._scrape = scrape
        self.scraper.enqueue(["a"], {"mode": "quick"})
        self.run_queue()
        self.assertEqual(self.scraper.last_batch["errors"], 0)

    def test_queued_label_and_kept_message_survive_a_missing_drive(self):
        self.scraper._unsaved = {"b": "kept"}
        self.scraper.pending = {"a": {"mode": "quick"}}
        with mock.patch.object(self.db, "set_status", side_effect=FileNotFoundError("D:\\")):
            self.scraper._requeued("a")
            self.scraper._save_errors()
        self.assertEqual(self.scraper._unsaved, {"b": "kept"})
        with mock.patch.object(self.db, "get_setting", side_effect=FileNotFoundError("D:\\")):
            self.assertEqual(self.scraper._pace(), "normal")

    def test_partly_refused_refresh_is_not_repeated_right_away(self):
        import sqlite3

        self.db.set_settings({"auto_refresh_minutes": "10"})
        clock = [time.time()]

        def refuse(names, job):
            tries.append(names)
            self.scraper.pending.update(queued)
            raise sqlite3.OperationalError("locked")

        for queued, expected in (({"a": {"mode": "quick"}}, 1), ({}, 21)):   # 20 minutes: checks 20 to 40
            with self.subTest(queued=len(queued)):
                tries, self.scraper.pending = [], {}
                with mock.patch.object(self.scraper, "enqueue", refuse):
                    self.tick(39 if queued else 40, clock)
                self.assertEqual(len(tries), expected)

    def test_old_error_does_not_replace_the_result_of_a_newer_job(self):
        self.scraper._unsaved = {"a": "old", "b": "old"}
        self.scraper.enqueue(["a"], {"mode": "quick"})
        self.scraper._save_errors()
        self.assertEqual([self.status()[u][0] for u in ("a", "b")], ["queued", "error"])
        self.run_queue()
        self.assertEqual(self.status()["a"], ("done", ""))
        self.assertEqual(self.scraper._unsaved, {})

    def test_queued_label_that_cannot_be_written_does_not_stop_the_worker(self):
        import sqlite3

        real = self.db.set_status

        def scrape(key, job):
            real(key, "done")
            if len(runs) == 0:
                self.scraper.enqueue([key], {"mode": "quick"})
            runs.append(key)

        def set_status(key, status, message=""):
            if status == "queued":
                raise sqlite3.OperationalError("database is locked")
            real(key, status, message)

        runs = []
        self.scraper._scrape = scrape
        self.scraper.enqueue(["a"], {"mode": "quick"})
        with mock.patch.object(self.db, "set_status", set_status):
            self.run_queue()
        self.assertEqual(runs, ["a", "a"])

    def test_nothing_is_queued_when_the_database_refuses(self):
        import sqlite3

        with mock.patch.object(self.db, "set_status", side_effect=sqlite3.OperationalError("full")):
            with self.assertRaises(sqlite3.Error):
                self.scraper.enqueue(["a"], {"mode": "quick"})
        self.assertEqual((self.scraper.pending, self.scraper.batch, self.scraper.jobs.qsize()), ({}, None, 0))

    def test_pace_falls_back_to_normal(self):
        import sqlite3

        self.assertEqual(self.scraper._pace(), "normal")
        self.db.set_settings({"scan_pace": "slow"})
        self.assertEqual(self.scraper._pace(), "slow")
        with mock.patch.object(self.db, "get_setting", side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(self.scraper._pace(), "normal")

    def test_auto_refresh_survives_an_error_and_retries_soon(self):
        import sqlite3

        self.db.set_settings({"auto_refresh_minutes": "10"})
        clock = [time.time()]
        names = [sqlite3.OperationalError("locked"), ["a"]]
        with mock.patch.object(self.db, "all_usernames", side_effect=names):
            self.tick(21, clock)   # 10 minutes and one more check
        self.assertEqual(list(self.scraper.pending), ["a"])

    def test_daily_backup_while_the_tool_stays_open(self):
        clock = [time.time()]
        first = self.db.backup_now()
        os.utime(first, (clock[0], clock[0]))
        self.tick(22 * 120 + 60, clock)   # 22.5 hours of 30-second steps
        self.assertEqual(self.db.list_backups(), [first])
        self.tick(2 * 120 + 5, clock)
        self.assertEqual(len(self.db.list_backups()), 2)

    def test_failing_backup_is_tried_once_an_hour(self):
        clock = [time.time()]
        with mock.patch.object(self.db, "backup_now", return_value=None) as backup:
            self.tick(5 * 120 + 1, clock)
        self.assertEqual(backup.call_count, 5)


class JobTest(unittest.TestCase):
    def test_normalize_job(self):
        from scraper import normalize_job

        self.assertEqual(normalize_job({"mode": "quick"}), {"mode": "quick"})
        self.assertEqual(
            normalize_job({"mode": "videos", "ids": ["1", 2, "x", "1", ""]}),
            {"mode": "videos", "ids": ["1", "2"]},
        )
        scan = normalize_job({"mode": "scan", "limit": "5", "since": 900, "until": 100})
        self.assertEqual((scan["limit"], scan["since"], scan["until"]), (5, 100, 900))
        by_days = normalize_job({"mode": "scan", "days": 7})
        self.assertEqual(by_days["until"], 0)
        self.assertGreater(by_days["since"], 0)
        self.assertEqual(normalize_job({"mode": "scan", "limit": -3})["limit"], 0)

    def test_describe_job(self):
        from scraper import describe_job, normalize_job

        self.assertEqual(describe_job({"mode": "quick"}), "Cập nhật nhanh")
        self.assertEqual(describe_job(normalize_job({"mode": "scan"})), "Quét toàn bộ video")
        self.assertEqual(describe_job(normalize_job({"mode": "scan", "days": 7})), "Quét 7 ngày qua")
        self.assertEqual(describe_job(normalize_job({"mode": "scan", "limit": 3})), "Quét 3 video gần nhất")
        self.assertEqual(
            describe_job(normalize_job({"mode": "videos", "ids": ["1", "2"]})), "Cập nhật view 2 video"
        )


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.db = _fresh_db("queue")
        self.db.add_channels(["demo", "other"])
        self.scraper = _make_scraper()

    def test_quick_does_not_replace_pending_job_but_scan_upgrades_it(self):
        s = self.scraper
        self.assertEqual(s.enqueue(["demo"], {"mode": "quick"}), 1)
        self.assertEqual(s.enqueue(["demo"], {"mode": "quick"}), 0)
        self.assertEqual(s.enqueue(["demo"], {"mode": "scan", "limit": 5}), 1)
        self.assertEqual(s.pending["demo"]["mode"], "scan")
        self.assertEqual(s.jobs.qsize(), 1)
        self.assertEqual(s.enqueue(["demo"], {"mode": "quick"}), 0)
        self.assertEqual(s.pending["demo"]["mode"], "scan")

    def test_video_jobs_merge_ids_in_their_own_slot(self):
        s = self.scraper
        s.enqueue(["demo"], {"mode": "videos", "ids": ["1", "2"]})
        s.enqueue(["demo"], {"mode": "videos", "ids": ["2", "3"]})
        s.enqueue(["demo"], {"mode": "quick"})
        self.assertEqual(s.pending["demo#videos"], {"mode": "videos", "ids": ["1", "2", "3"]})
        self.assertEqual(s.pending["demo"], {"mode": "quick"})
        self.assertEqual(s.jobs.qsize(), 2)

    def test_status_matches_what_the_page_reads(self):
        s = self.scraper
        self.assertEqual(s.status(), {"queue": 0, "current": None, "pause": None, "batch": None, "last": None})
        s.enqueue(["demo", "other"], {"mode": "quick"})
        self.assertEqual(s.status()["queue"], 2)
        s.current = {"username": "demo", "label": "Cập nhật nhanh", "videos": 0, "total": 0, "started": 1}
        status = s.status()
        self.assertEqual(status["queue"], 3)
        self.assertEqual(status["current"]["label"], "Cập nhật nhanh")
        self.assertIsNot(status["current"], s.current)

    def test_status_tells_a_slow_scan_from_a_stuck_one(self):
        s = self.scraper
        now = time.time()
        s.current = {"username": "demo", "label": "x", "videos": 0, "total": 0, "started": now - 300,
                     "beat": time.monotonic() - 5}
        current = s.status()["current"]
        self.assertFalse(current["stalled"])
        self.assertGreaterEqual(current["elapsed"], 300)
        s.current["beat"] = time.monotonic() - 200
        current = s.status()["current"]
        self.assertTrue(current["stalled"])
        self.assertGreaterEqual(current["idle"], 200)
        s._beat("Đang cuộn")
        current = s.status()["current"]
        self.assertFalse(current["stalled"])
        self.assertEqual(current["step"], "Đang cuộn")

    def test_beat_without_a_running_job_does_nothing(self):
        self.scraper._beat("x")
        self.assertIsNone(self.scraper.current)

    def test_status_estimates_the_time_left_from_the_jobs_done(self):
        s = self.scraper
        s.batch = {"total": 10, "done": 1, "errors": 0, "started": time.time() - 60}
        self.assertIsNone(s.status()["batch"]["eta"])   # one job is too little to guess from
        s.batch["done"] = 2
        self.assertAlmostEqual(s.status()["batch"]["eta"], 240, delta=5)   # 30 s each, 8 to go
        s.batch["done"] = 10
        self.assertIsNone(s.status()["batch"]["eta"])

    def test_batch_counts_failures_keeps_a_summary_and_pings_the_tray(self):
        import scraper as scraper_module

        s = self.scraper
        self.db.add_channels(["bad"])
        s._scrape = lambda key, job: self.db.set_status(key, "error" if key == "bad" else "done", "boom" if key == "bad" else "")
        pings = []
        s.enqueue(["demo", "other", "bad"], {"mode": "quick"})
        self.assertEqual(s.status()["batch"], {"total": 3, "done": 0, "errors": 0, "eta": None})
        with mock.patch.object(scraper_module, "_notify_tray_text", lambda text, title="": text and pings.append(text)):
            self.assertTrue(_run_worker(s, lambda: s.last_batch))
            # The notice goes out from the worker thread right after the summary is stored.
            self.assertTrue(_wait_until(lambda: pings))
        self.assertIsNone(s.status()["batch"])
        last = s.status()["last"]
        self.assertEqual((last["done"], last["errors"]), (3, 1))
        self.assertGreaterEqual(last["ago"], 0)
        self.assertEqual(len(pings), 1)
        self.assertIn("Quét xong 3 kênh, 1 kênh lỗi", pings[0])
        # The next run starts a fresh batch and clears the old summary. A scraper without a worker thread: a live one would
        # pick the job up seconds later and write into the database of whichever test is running by then.
        fresh = _make_scraper()
        fresh.last_batch = s.last_batch
        fresh.enqueue(["demo"], {"mode": "quick"})
        self.assertIsNone(fresh.status()["last"])
        self.assertEqual(fresh.status()["batch"]["total"], 1)

    def test_a_failed_job_is_counted_even_when_its_channel_was_queued_again_meanwhile(self):
        s = self.scraper
        first = []

        def scrape(key, job):
            if first:
                self.db.set_status(key, "done", "")
                return
            first.append(key)
            s.enqueue([key], {"mode": "scan", "limit": 1})   # queued while this one runs: the channel goes back to "queued"
            self.db.set_status(key, "error", "boom")

        s._scrape = scrape
        s.enqueue(["demo"], {"mode": "quick"})
        self.assertTrue(_run_worker(s, lambda: s.last_batch))
        assert s.last_batch is not None
        self.assertEqual((s.last_batch["done"], s.last_batch["errors"]), (2, 1))

    def test_opening_the_browser_reports_progress_for_every_launch_attempt(self):
        import scraper as scraper_module

        s = self.scraper
        s.current = {"username": "demo", "label": "x", "videos": 0, "total": 0, "started": 1.0, "beat": 1.0}
        beats, real_beat = [], s._beat

        def spy(step=None):
            beats.append(step)
            real_beat(step)

        class Chromium:
            def launch_persistent_context(self, *args, channel=None, **kwargs):
                if channel:
                    raise RuntimeError(f"{channel} is not installed")
                return "context"

        class Playwright:
            chromium = Chromium()

        with mock.patch.object(scraper_module, "sync_playwright", lambda: mock.Mock(start=lambda: Playwright())), \
                mock.patch.object(s, "_beat", spy):
            self.assertEqual(s._browser(), "context")
        # One report before starting, one before each of the three launch attempts (msedge, chrome, bundled chromium).
        self.assertEqual(beats, ["Đang mở trình duyệt", None, None, None])
        self.assertGreater(s.current["beat"], 1.0)

    def test_a_lone_clean_job_leaves_a_summary_but_no_tray_ping(self):
        import scraper as scraper_module

        s = self.scraper
        pings = []
        # Called directly, without a worker thread: the absence of a notice is then not a race against that thread.
        s.batch = {"total": 1, "done": 0, "errors": 0, "started": time.time()}
        with mock.patch.object(scraper_module, "_notify_tray_text", lambda text, title="": text and pings.append(text)):
            s._batch_job_done(False)
        assert s.last_batch is not None
        self.assertEqual(s.last_batch["done"], 1)
        self.assertEqual(pings, [])

    def test_a_lone_failed_job_does_ping_the_tray(self):
        import scraper as scraper_module

        s = self.scraper
        pings = []
        s.batch = {"total": 1, "done": 0, "errors": 0, "started": time.time()}
        with mock.patch.object(scraper_module, "_notify_tray_text", lambda text, title="": text and pings.append(text)):
            s._batch_job_done(True)
        self.assertEqual(len(pings), 1)
        self.assertIn("Quét xong 1 kênh, 1 kênh lỗi", pings[0])

    def test_duration_text(self):
        from scraper import duration_text

        self.assertEqual([duration_text(s) for s in (5, 59, 60, 200, 599, 600, 1805)],
                         ["5 giây", "59 giây", "1 phút", "3 phút 20 giây", "9 phút 59 giây", "10 phút", "30 phút"])

    def test_deleted_channel_is_skipped(self):
        s = self.scraper
        calls = []
        s._scrape = lambda key, job: calls.append(key)
        s.enqueue(["demo", "other"], {"mode": "quick"})
        self.db.delete_channels(["demo"])
        self.assertTrue(_run_worker(s, lambda: s.jobs.empty() and calls))
        self.assertEqual(calls, ["other"])

    def test_videos_mode_skips_channel_scrape(self):
        s = self.scraper
        calls = []
        s._update_videos = lambda key, ids: calls.append(("videos", key, ids))
        s._scrape = lambda key, job: calls.append(("scrape", key))
        s.enqueue(["demo"], {"mode": "videos", "ids": ["1", "2"]})
        self.assertTrue(_run_worker(s, lambda: calls))
        self.assertEqual(calls, [("videos", "demo", ["1", "2"])])

    def test_job_queued_while_running_goes_back_to_waiting(self):
        s = self.scraper
        seen = []

        def scrape(key, job):
            if seen:
                return
            s.enqueue([key], {"mode": "scan", "limit": 1})
            seen.append(self.db.get_channel(key)["status"])

        s._scrape = scrape
        s.enqueue(["demo"], {"mode": "quick"})
        # Stop the worker before it picks up the job just queued: only the state right after the first job matters.
        gate = threading.Event()
        real_set_status = self.db.set_status

        def set_status(key, status, *rest):
            real_set_status(key, status, *rest)
            if status == "queued" and seen:
                gate.set()

        with mock.patch.object(self.db, "set_status", set_status):
            with mock.patch("time.sleep", lambda seconds: gate.wait(5) and threading.Event().wait(60)):
                threading.Thread(target=s._run, daemon=True).start()
                self.assertTrue(gate.wait(10))
        self.assertEqual(seen, ["running"])
        self.assertEqual(self.db.get_channel("demo")["status"], "queued")
        self.assertEqual(s.pending["demo"]["mode"], "scan")


class _Response:
    def __init__(self, url, payload):
        self.url = url
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Mouse:
    def __init__(self):
        self.wheels = []

    def wheel(self, x, y):
        self.wheels.append((x, y))


class _Locator:
    def __init__(self, selector, html):
        self.selector = selector
        self.html = html

    def count(self):
        if "#captcha-container" in self.selector and 'id="captcha-container"' in self.html:
            return 1
        if "captcha_verify_container" in self.selector and "captcha_verify_container" in self.html:
            return 1
        if "[class*='captcha']" in self.selector and 'class="secsdk-captcha"' in self.html:
            return 1
        return 0


class _Page:
    html = "<html>captcha word only</html>"

    def __init__(self, payloads):
        self._payloads = list(payloads)
        self.mouse = _Mouse()
        self._handler = None
        self.scrolls = 0
        self.closed = False

    def on(self, event, handler):
        self._handler = handler

    def goto(self, url, **kwargs):
        self._emit()

    def evaluate(self, script):
        if "scrollTo" in script:
            self.scrolls += 1
            self._emit()
            return None
        if "UNIVERSAL_DATA" in script:
            return (
                '{"__DEFAULT_SCOPE__":{"webapp.user-detail":{"userInfo":{"user":'
                '{"uniqueId":"demo","nickname":"Demo","privateAccount":false,"secUid":"s",'
                '"verified":false,"signature":"","createTime":1},"stats":{"followerCount":3,'
                '"followingCount":1,"heartCount":2,"videoCount":2}}}}}'
            )
        return None

    def wait_for_timeout(self, ms):
        return None

    def close(self):
        self.closed = True

    def locator(self, selector):
        return _Locator(selector, self.html)

    def _emit(self):
        if self._payloads and self._handler:
            self._handler(self._payloads.pop(0))


class _Context:
    def __init__(self, page):
        self.page = page

    def new_page(self):
        return self.page


def _item_list(*items, has_more=False, author=None):
    return _Response(
        "https://www.tiktok.com/api/post/item_list?cursor=0",
        {"hasMore": has_more, "itemList": [
            {"id": i[0], "desc": "", "createTime": i[1], "stats": {"playCount": i[2]}, "video": {},
             "author": {"uniqueId": author} if author else None} for i in items
        ]},
    )


def _scrape(name, page, job, setup=None):
    from scraper import normalize_job

    db = _fresh_db(name)
    db.add_channels(["demo"])
    if setup:
        setup(db)
    scraper = _make_scraper()
    scraper._browser = lambda: _Context(page)
    scraper._scrape("demo", normalize_job(job))
    return db, scraper


class ScrapeTest(unittest.TestCase):
    def test_scan_stops_when_has_more_is_false(self):
        page = _Page([_item_list(("2", 200, 5), ("1", 100, 9))])
        db, _ = _scrape("scroll", page, {"mode": "scan"})
        self.assertEqual(page.scrolls, 0)
        self.assertEqual(page.mouse.wheels, [])
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["2", "1"])
        channel = db.get_channel("demo")
        self.assertEqual(channel["status"], "done")
        self.assertEqual(channel["followers"], 3)
        self.assertTrue(page.closed)

    def test_scan_keeps_scrolling_while_tiktok_has_more(self):
        page = _Page([
            _item_list(("3", 300, 1), has_more=True),
            _item_list(("2", 200, 1), has_more=True),
            _item_list(("1", 100, 1), has_more=False),
        ])
        db, _ = _scrape("scroll-more", page, {"mode": "scan"})
        self.assertEqual(page.scrolls, 2)
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["3", "2", "1"])

    def test_quick_mode_never_scrolls(self):
        page = _Page([_item_list(("2", 200, 1), has_more=True), _item_list(("1", 100, 1))])
        db, _ = _scrape("quick", page, {"mode": "quick"})
        self.assertEqual(page.scrolls, 0)
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["2"])
        self.assertEqual(db.get_channel("demo")["message"], "")

    def test_limit_counts_pinned_videos_extra(self):
        # Three old pinned videos sit at the top of the list: stop at limit + 3 so the newest video is still seen.
        pinned = [("p1", 10, 1), ("p2", 11, 1), ("p3", 12, 1)]
        page = _Page([
            _item_list(*pinned, ("n2", 500, 1), has_more=True),
            _item_list(("n1", 600, 1), has_more=True),
            _item_list(("older", 50, 1), has_more=True),
        ])
        db, _ = _scrape("pinned", page, {"mode": "scan", "limit": 2})
        ids = [v["id"] for v in db.list_videos("demo")]
        self.assertEqual(ids, ["n1", "n2"])
        self.assertEqual(page.scrolls, 1)

    def test_since_drops_older_videos_and_pinned_video_does_not_stop_early(self):
        page = _Page([
            _item_list(("pin", 10, 1), ("a", 900, 1), ("b", 800, 1), has_more=True),
            _item_list(("c", 700, 1), ("d", 100, 1), has_more=True),
            _item_list(("e", 50, 1), has_more=False),
        ])
        db, _ = _scrape("since", page, {"mode": "scan", "since": 600})
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["a", "b", "c"])
        self.assertIsNone(db.get_channel("demo")["full_scan_at"])

    def test_renamed_channel_takes_its_videos_along(self):
        # TikTok keeps the video ids when a channel changes its username; the old name stays in the list.
        def seed(db):
            db.add_channels(["old_name"])
            db.finish_scan("old_name", [_video("1", play=4), _video("2")], full=True)

        page = _Page([_item_list(("1", 100, 9), ("2", 200, 3), author="Demo")])
        db, _ = _scrape("renamed", page, {"mode": "scan"}, seed)
        self.assertEqual({v["id"] for v in db.list_videos("demo")}, {"1", "2"})
        self.assertEqual({c["username"]: c["total_views"] for c in db.list_channels()}, {"demo": 12, "old_name": None})
        import insights
        over = insights.overview()
        self.assertEqual(over["series"][-1]["total_views"], over["totals"]["total_views"])   # not counted twice
        # Removing the old name must not take the videos away from the new one, and the view history is kept.
        db.delete_channels(["old_name"])
        self.assertEqual({v["id"]: v["prev_play"] for v in db.list_videos("demo")}, {"1": 4, "2": 1})

    def test_video_of_another_author_stays_with_its_channel(self):
        # The same id can be listed under two tracked channels: only a renamed author moves it.
        def seed(db):
            db.add_channels(["partner"])
            db.finish_scan("partner", [_video("1", play=4)], full=True)

        for author in ("partner", None):
            with self.subTest(author):
                page = _Page([_item_list(("1", 100, 9), author=author)])
                db, _ = _scrape(f"shared-{author}", page, {"mode": "scan"}, seed)
                self.assertEqual([v["play"] for v in db.list_videos("partner")], [9])
                self.assertEqual(db.list_videos("demo"), [])
                with db._conn() as c:   # nothing moved, so scanning demo adds no snapshot for the partner
                    self.assertEqual(c.execute("SELECT COUNT(*) FROM snapshots WHERE username='partner'").fetchone()[0], 1)

    def test_full_scan_removes_vanished_videos_only_when_complete(self):
        def seed(db):
            db.finish_scan("demo", [_video("gone")], full=False)

        db, _ = _scrape("full-ok", _Page([_item_list(("1", 100, 1))]), {"mode": "scan"}, seed)
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["1"])
        self.assertIsNotNone(db.get_channel("demo")["full_scan_at"])
        # Incomplete scan (has_more is still set but TikTok stops returning more): old videos must not be deleted.
        pages = [_item_list(("1", 100, 1), has_more=True)]
        db, _ = _scrape("full-partial", _Page(pages), {"mode": "scan"}, seed)
        self.assertEqual({v["id"] for v in db.list_videos("demo")}, {"1", "gone"})
        self.assertIn("TikTok ngừng trả thêm", db.get_channel("demo")["message"])

    def test_full_scan_keeps_videos_when_a_page_of_the_list_is_missing(self):
        def seed(db):
            db.finish_scan("demo", [_video("1"), _video("old")], full=False)

        def reply(cursor, payload):
            return _Response(f"https://www.tiktok.com/api/post/item_list?cursor={cursor}", payload)

        def items(*ids, has_more):
            return {"hasMore": has_more, "itemList": [{"id": i, "createTime": 100} for i in ids]}

        first = reply(0, items("1", has_more=True))
        cases = {
            "refused": [first, reply(5, {"statusCode": 10101})],
            "no-has-more": [reply(0, {"itemList": [{"id": "1", "createTime": 100}]})],
            "refused-with-an-empty-list": [first, reply(5, {"statusCode": 10101, **items(has_more=False)})],
            "unreadable": [first, reply(5, ValueError("empty body")), reply(9, items("2", has_more=False))],
            "not-an-object": [first, reply(5, None)],
            "empty-list": [reply(0, items(has_more=False))],
        }
        for name, pages in cases.items():
            with self.subTest(name):
                db, _ = _scrape(f"missing-{name}", _Page(pages), {"mode": "scan"}, seed)
                self.assertIn("old", [v["id"] for v in db.list_videos("demo")])
                channel = db.get_channel("demo")
                self.assertIsNone(channel["full_scan_at"])
                self.assertIn("TikTok ngừng trả thêm", channel["message"])

        # An empty last page before the video count is reached: a cut list or hidden videos, so nothing is deleted.
        db, _ = _scrape("missing-cut-short", _Page([first, reply(5, items(has_more=False))]), {"mode": "scan"}, seed)
        self.assertIn("old", [v["id"] for v in db.list_videos("demo")])
        channel = db.get_channel("demo")
        self.assertIsNone(channel["full_scan_at"])
        self.assertTrue(channel["message"].endswith(": 1 video"), channel["message"])

        # Every page arrived in the end (asked for twice, or closed by an empty page): the scan is complete.
        cases = {
            "retried": [first, reply(5, ValueError("empty body")), reply(5, items("2", has_more=False))],
            "refused-duplicate": [first, reply(0, {"statusCode": 10101}), reply(5, items("2", has_more=False))],
            "empty-last-page": [first, reply(5, items("2", has_more=True)), reply(9, items(has_more=False))],
        }
        for name, pages in cases.items():
            with self.subTest(name):
                db, _ = _scrape(f"whole-{name}", _Page(pages), {"mode": "scan"}, seed)
                self.assertEqual({v["id"] for v in db.list_videos("demo")}, {"1", "2"})
                channel = db.get_channel("demo")
                self.assertIsNotNone(channel["full_scan_at"])
                self.assertEqual(channel["message"], "")

    def test_full_scan_of_an_empty_list_deletes_only_when_the_channel_reports_zero_videos(self):
        def seed(db):
            db.finish_scan("demo", [_video("old")], full=False)

        class Counted(_Page):
            stats = ""

            def evaluate(self, script):
                value = super().evaluate(script)
                return value.replace(',"videoCount":2', self.stats) if value else value

        no_id = _Response("https://www.tiktok.com/api/post/item_list?cursor=0", {"hasMore": False, "itemList": [{"desc": ""}]})
        no_id_first = _Response("https://www.tiktok.com/api/post/item_list?cursor=0", {"hasMore": True, "itemList": [{"desc": ""}]})
        refused = _Response("https://www.tiktok.com/api/post/item_list?cursor=0", {"hasMore": False, "status_code": 10101, "itemList": []})
        cases = {   # name: (videoCount as sent, list pages, are the stored videos deleted)
            "zero": (',"videoCount":0', [_item_list()], True),
            "zero-without-item-list": (   # what TikTok really sends for a channel with no videos
                ',"videoCount":0', [_Response("https://www.tiktok.com/api/post/item_list?cursor=0", {"hasMore": False, "statusCode": 0})], True),
            "zero-as-text": (',"videoCount":"0"', [_item_list()], True),
            "missing": ("", [_item_list()], False),
            "null": (',"videoCount":null', [_item_list()], False),
            "unreadable": (',"videoCount":"n/a"', [_item_list()], False),
            "zero-without-a-list": (',"videoCount":0', [], False),
            "zero-but-videos-without-id": (',"videoCount":0', [no_id], False),
            "zero-but-videos-without-id-then-an-empty-page": (',"videoCount":0', [no_id_first, _item_list()], False),
            "zero-but-the-list-is-refused": (',"videoCount":0', [refused], False),
            "missing-with-an-empty-last-page": ("", [_item_list(("1", 100, 1), has_more=True), _item_list()], False),
            "zero-but-a-video-is-listed": (',"videoCount":0', [_item_list(("1", 100, 1), has_more=True), _item_list()], False),
            "zero-in-one-of-two-counts": (',"videoCount":12},"statsV2":{"videoCount":"0"', [_item_list()], False),
            "zero-in-both-counts": (',"videoCount":0},"statsV2":{"videoCount":"0"', [_item_list()], True),
        }
        for name, (stats, pages, deleted) in cases.items():
            with self.subTest(name):
                page = Counted(pages)
                page.stats = stats
                db, _ = _scrape(f"zero-{name}", page, {"mode": "scan"}, seed)
                self.assertEqual("old" not in [v["id"] for v in db.list_videos("demo")], deleted)
                self.assertEqual(db.get_channel("demo")["full_scan_at"] is not None, deleted)

        # A captcha on the page: the empty list may be TikTok holding the videos back.
        page = Counted([_item_list()])
        page.stats = ',"videoCount":0'
        page.html = '<div id="captcha-container"></div>'
        db, _ = _scrape("zero-captcha", page, {"mode": "scan"}, seed)
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["old"])
        self.assertEqual(db.get_channel("demo")["status"], "error")   # and the user hears about the captcha

        # The same for a captcha that shows up late, and for a page that cannot be asked about one.
        class Late(Counted):
            stats, checks = ',"videoCount":0', 0

            def locator(self, selector):
                self.checks += 1
                if self.checks == 1:
                    return super().locator(selector)
                return _Locator(selector, '<div id="captcha-container"></div>')

        class Unreadable(Counted):
            stats = ',"videoCount":0'

            def locator(self, selector):
                raise RuntimeError("Execution context was destroyed")

        for page, status in ((Late([_item_list()]), "error"), (Unreadable([_item_list()]), "done")):
            with self.subTest(type(page).__name__):
                db, _ = _scrape("zero-captcha-late", page, {"mode": "scan"}, seed)
                self.assertEqual([v["id"] for v in db.list_videos("demo")], ["old"])
                self.assertEqual(db.get_channel("demo")["status"], status)

        # With videos in the list the captcha did not get in the way: an ordinary scan.
        page = _Page([_item_list(("1", 100, 1), ("2", 100, 1))])
        page.html = '<div id="captcha-container"></div>'
        db, _ = _scrape("captcha-but-videos", page, {"mode": "scan"}, seed)
        self.assertEqual({v["id"] for v in db.list_videos("demo")}, {"1", "2"})
        self.assertEqual(db.get_channel("demo")["status"], "done")

        # A quick update or a filtered scan never deletes, whatever the count says.
        for job in ({"mode": "quick"}, {"mode": "scan", "limit": 5}):
            with self.subTest(job):
                page = Counted([_item_list()])
                page.stats = ',"videoCount":0'
                db, _ = _scrape(f"zero-job-{len(job)}", page, job, seed)
                self.assertEqual([v["id"] for v in db.list_videos("demo")], ["old"])

    def test_username_taken_over_by_another_account_changes_nothing(self):
        def seed(db):
            db.save_channel_info("demo", {"sec_uid": "first-owner", "followers": 9})
            db.finish_scan("demo", [_video("old")], full=True)

        class Owner(_Page):
            swap = ("", "")

            def evaluate(self, script):
                value = super().evaluate(script)
                return value.replace(*self.swap) if value else value

        none, private = ('"videoCount":2', '"videoCount":0'), ('"privateAccount":false', '"privateAccount":true')
        cases = {   # name: (list page, what differs in the channel page, job)
            "no-videos": (_item_list(), none, {"mode": "scan"}),
            "with-videos": (_item_list(("new", 100, 1), ("new2", 100, 1)), ("", ""), {"mode": "scan"}),
            "private": (_item_list(), private, {"mode": "scan"}),
            "quick": (_item_list(("new", 100, 1)), ("", ""), {"mode": "quick"}),
        }
        for name, (reply, swap, job) in cases.items():
            with self.subTest(name):
                page = Owner([reply])
                page.swap = swap
                db, scraper = _scrape(f"owner-{name}", page, job, seed)
                self.assertEqual([v["id"] for v in db.list_videos("demo")], ["old"])
                channel = db.get_channel("demo")
                self.assertEqual(channel["status"], "error")
                self.assertIn("tài khoản TikTok khác", channel["message"])
                # The first owner is remembered, or the next scan would take the new one for the same account and delete.
                self.assertEqual((channel["sec_uid"], channel["followers"]), ("first-owner", 9))
                with db._conn() as c:
                    self.assertEqual(c.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)
                self.assertEqual(scraper._flags, set())   # TikTok did not push back: no pause for the queue
                self.assertTrue(page.closed)

        # Deleting the name and adding it again starts over with the new owner.
        db.delete_channels(["demo"])
        db.add_channels(["demo"])
        scraper._browser = lambda: _Context(_Page([_item_list(("new", 100, 1))]))
        scraper._scrape("demo", {"mode": "scan"})
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["new"])
        self.assertEqual(db.get_channel("demo")["sec_uid"], "s")

    def test_account_id_missing_from_the_page_keeps_the_known_one(self):
        class NoId(_Page):
            def evaluate(self, script):
                value = super().evaluate(script)
                return value.replace('"secUid":"s",', "") if value else value

        db, _ = _scrape("owner-unknown", NoId([_item_list(("1", 100, 1))]), {"mode": "scan"},
                        lambda db: db.save_channel_info("demo", {"sec_uid": "first-owner"}))
        channel = db.get_channel("demo")
        self.assertEqual((channel["status"], channel["sec_uid"]), ("done", "first-owner"))

        # Nobody knows whose list this is, so it deletes nothing.
        def seed(db):
            db.save_channel_info("demo", {"sec_uid": "first-owner"})
            db.finish_scan("demo", [_video("old")], full=False)

        db, _ = _scrape("owner-unknown-full", NoId([_item_list(("1", 100, 1), ("2", 100, 1))]), {"mode": "scan"}, seed)
        self.assertEqual({v["id"] for v in db.list_videos("demo")}, {"1", "2", "old"})

    def test_private_channel_has_no_videos(self):
        class Private(_Page):
            def evaluate(self, script):
                return (
                    '{"__DEFAULT_SCOPE__":{"webapp.user-detail":{"userInfo":{"user":'
                    '{"uniqueId":"demo","privateAccount":true},"stats":{"videoCount":4}}}}}'
                )

        db, _ = _scrape("private", Private([]), {"mode": "scan"})
        channel = db.get_channel("demo")
        self.assertEqual(channel["status"], "done")
        self.assertEqual(channel["private"], 1)
        self.assertIn("riêng tư", channel["message"])

    def test_missing_channel_reports_reason(self):
        class Missing(_Page):
            def evaluate(self, script):
                return '{"__DEFAULT_SCOPE__":{"webapp.user-detail":{"statusCode":10221}}}'

        db, _ = _scrape("missing", Missing([]), {"mode": "quick"})
        channel = db.get_channel("demo")
        self.assertEqual(channel["status"], "error")
        self.assertEqual(channel["message"], "Kênh không tồn tại hoặc bị khóa")

    def test_progress_is_visible_while_scanning(self):
        page = _Page([_item_list(("2", 200, 5), ("1", 100, 9))])

        from scraper import normalize_job

        db = _fresh_db("progress")
        db.add_channels(["demo"])
        scraper = _make_scraper()
        scraper.current = {"username": "demo", "label": "", "videos": 0, "total": 0, "started": 0}
        scraper._browser = lambda: _Context(page)
        scraper._scrape("demo", normalize_job({"mode": "scan"}))
        self.assertEqual(scraper.current["videos"], 2)


class _NavigatingPage(_Page):
    def __init__(self, payloads):
        super().__init__(payloads)
        self.navigations = 0
        self.load_waits = 0

    def evaluate(self, script):
        if "UNIVERSAL_DATA" in script and not self.navigations:
            self.navigations += 1
            raise RuntimeError(
                "Page.evaluate: Execution context was destroyed, most likely because of a navigation"
            )
        return super().evaluate(script)

    def wait_for_load_state(self, state, timeout=None):
        self.load_waits += 1


class NavigationTest(unittest.TestCase):
    def test_scan_survives_navigation_during_evaluate(self):
        page = _NavigatingPage([_item_list(("1", 100, 9))])
        db, _ = _scrape("navigation", page, {"mode": "scan"})
        self.assertEqual(page.navigations, 1)
        self.assertEqual(page.load_waits, 1)
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["1"])
        self.assertEqual(db.get_channel("demo")["status"], "done")

    def test_other_evaluate_errors_still_raise(self):
        from scraper import _evaluate_after_navigation

        class Broken:
            def evaluate(self, script):
                raise RuntimeError("Target page, context or browser has been closed")

        with self.assertRaises(RuntimeError):
            _evaluate_after_navigation(Broken(), "() => 1")


class _DetailPage:
    def __init__(self):
        self.urls = []
        self.closed = False

    def goto(self, url, **kwargs):
        self.urls.append(url)

    def evaluate(self, script):
        if "UNIVERSAL_DATA" not in script:
            return None
        video_id = self.urls[-1].rsplit("/", 1)[-1]
        if video_id == "missing":
            return None
        return (
            '{"__DEFAULT_SCOPE__":{"webapp.video-detail":{"itemInfo":{"itemStruct":'
            '{"id":"%s","desc":"kept","createTime":300,"stats":{"playCount":7},"video":{}}}}}}'
            % video_id
        )

    def wait_for_timeout(self, ms):
        return None

    def close(self):
        self.closed = True


class UpdateVideosTest(unittest.TestCase):
    def test_updates_found_video_and_counts_missing(self):
        db = _fresh_db("update")
        db.add_channels(["demo"])
        page = _DetailPage()
        scraper = _make_scraper()
        scraper.current = {"username": "demo", "videos": 0, "total": 2}
        scraper._browser = lambda: type("Ctx", (), {"new_page": lambda self: page})()
        scraper._update_videos("demo", ["kept", "missing"])
        self.assertTrue(page.closed)
        self.assertEqual(scraper.current["videos"], 2)
        self.assertEqual([video["id"] for video in db.list_videos("demo")], ["kept"])
        self.assertTrue(page.urls[0].endswith("/@demo/video/kept"))
        self.assertTrue(page.urls[1].endswith("/@demo/video/missing"))
        channel = db.get_channel("demo")
        self.assertEqual(channel["status"], "done")
        self.assertIn("Cập nhật view 1 video", channel["message"])
        self.assertIn("1 video không lấy được", channel["message"])


class CaptchaTest(unittest.TestCase):
    def test_word_in_html_is_not_a_widget(self):
        from scraper import Scraper

        page = _DetailPage()
        page.html = "<html>captcha word only</html>"
        page.locator = lambda selector: _Locator(selector, page.html)
        self.assertFalse(Scraper._has_captcha(page))
        page.html = '<div id="captcha-container"></div>'
        self.assertTrue(Scraper._has_captcha(page))

    def test_captcha_marks_channel_and_queue_moves_on(self):
        class CaptchaPage(_Page):
            html = '<div id="captcha-container"></div>'

        db = _fresh_db("captcha-queue")
        db.add_channels(["blocked", "ok"])
        scraper = _make_scraper()
        pages = {"blocked": CaptchaPage([]), "ok": _Page([_item_list(("9", 1, 1))])}
        order = []
        real_scrape = scraper._scrape

        def scrape(key, job):
            order.append(key)
            return real_scrape(key, job)

        scraper._scrape = scrape
        scraper._browser = lambda: _Context(pages[order[-1]])
        scraper.enqueue(["blocked", "ok"], {"mode": "quick"})

        def finished():
            return all(db.get_channel(k)["status"] in ("done", "error") for k in ("blocked", "ok"))

        self.assertTrue(_run_worker(scraper, finished))
        self.assertEqual(order, ["blocked", "ok"])
        blocked = db.get_channel("blocked")
        self.assertEqual(blocked["status"], "error")
        self.assertIn("captcha", blocked["message"])
        self.assertNotIn("Lỗi:", blocked["message"])
        self.assertIsNone(blocked["last_scan_at"])
        self.assertEqual(db.get_channel("ok")["status"], "done")


class _Cdp:
    def __init__(self, page):
        self.page = page

    def send(self, method, params=None):
        if method == "Browser.getWindowForTarget":
            return {"windowId": 7}
        if method == "Browser.setWindowBounds":
            onscreen = params["bounds"]["left"] >= 0
            self.page.moves.append(onscreen)
            self.page.onscreen = onscreen
        return {}

    def detach(self):
        pass


class _WindowContext:
    def __init__(self, page):
        self.page = page

    def new_cdp_session(self, page):
        return _Cdp(self.page)


class _SolvablePage(_Page):
    """The page has a captcha; the user "solves" it as soon as the window is brought on screen."""
    html = '<div id="captcha-container"></div>'

    def __init__(self, payloads=(), solves=True):
        super().__init__(payloads)
        self.moves = []
        self.onscreen = False
        self.solves = solves
        self.context = _WindowContext(self)
        self.brought_to_front = 0

    def bring_to_front(self):
        self.brought_to_front += 1

    def wait_for_timeout(self, ms):
        if self.onscreen and self.solves and ms == 2000:
            self.html = ""
            if not self._payloads:
                self._payloads.append(_item_list(("9", 1, 1)))


class ManualCaptchaTest(unittest.TestCase):
    def test_window_shown_then_hidden_when_solved(self):
        db = _fresh_db("captcha-solved")
        db.add_channels(["demo"])
        scraper = _make_scraper()
        page = _SolvablePage()
        self.assertTrue(scraper._wait_captcha_solved(page, "demo"))
        self.assertEqual(page.moves, [True, False])
        self.assertEqual(page.brought_to_front, 1)
        self.assertIn("captcha", db.get_channel("demo")["message"])

    def test_gives_up_then_cools_down_without_reopening_window(self):
        scraper = _make_scraper()
        scraper.CAPTCHA_WAIT_STEPS = 3
        page = _SolvablePage(solves=False)
        _fresh_db("captcha-giveup").add_channels(["demo"])
        self.assertFalse(scraper._wait_captcha_solved(page, "demo"))
        self.assertEqual(page.moves, [True, False])
        self.assertFalse(scraper._wait_captcha_solved(page, "demo"))
        self.assertEqual(page.moves, [True, False])  # the window is not shown again during the cooldown

    def test_no_wait_when_window_cannot_be_moved(self):
        scraper = _make_scraper()
        page = _Page([])
        page.html = '<div id="captcha-container"></div>'
        _fresh_db("captcha-nomove").add_channels(["demo"])
        self.assertFalse(scraper._wait_captcha_solved(page, "demo"))
        self.assertEqual(scraper._captcha_gave_up, 0.0)

    def test_scan_resumes_after_user_solves(self):
        db = _fresh_db("captcha-resume")
        db.add_channels(["demo"])
        scraper = _make_scraper()
        page = _SolvablePage()
        scraper._browser = lambda: _Context(page)
        scraper._execute("demo", __import__("scraper").normalize_job({"mode": "quick"}))
        ch = db.get_channel("demo")
        self.assertEqual(ch["status"], "done", ch["message"])
        self.assertEqual(page.moves, [True, False])
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["9"])


class StuckScanTest(unittest.TestCase):
    def test_only_a_job_without_a_sign_of_life_loses_its_browser(self):
        import scraper as mod

        scraper = _make_scraper()
        with mock.patch.object(mod, "_own_browsers", return_value=[]) as find, mock.patch("os.kill") as kill:
            scraper._free_stuck_scan()   # nothing is running
            scraper.current = {"username": "demo", "started": time.time(), "beat": time.monotonic() - mod.STALL_AFTER + 5}
            scraper._free_stuck_scan()
            find.assert_not_called()
            stale = scraper.current["beat"] = time.monotonic() - mod.STALL_AFTER - 1
            scraper._free_stuck_scan()
            self.assertTrue(scraper.status()["current"]["stalled"])   # no browser found: keep warning, try again
            find.return_value = [11, 12]
            kill.side_effect = OSError
            scraper._free_stuck_scan()
            self.assertTrue(scraper.status()["current"]["stalled"])   # none could be ended
            kill.side_effect = [None, OSError]
            scraper._free_stuck_scan()
            self.assertFalse(scraper.status()["current"]["stalled"])
            self.assertEqual(scraper._freed_at, scraper.current["beat"])
            scraper._free_stuck_scan()   # the retry gets its own full wait
            self.assertEqual((find.call_count, kill.call_count), (3, 4))

            # While the processes are listed the scan goes on by itself, or the next one starts.
            other = {"username": "other", "started": time.time(), "beat": stale}
            for name, change in (("went on", scraper._beat), ("next job", lambda: setattr(scraper, "current", other)),
                                 ("finished", lambda: setattr(scraper, "current", None))):
                with self.subTest(name):
                    scraper.current = {"username": "demo", "started": time.time(), "beat": stale}
                    kill.reset_mock(side_effect=True)
                    find.side_effect = lambda: change() or [11]
                    scraper._free_stuck_scan()
                    kill.assert_not_called()

    def test_slow_browser_start_is_tried_again(self):
        import scraper as mod

        _fresh_db("slow-start")
        for error, transient in (("Timeout 90000ms exceeded.", True), ("Chromium distribution 'msedge' is not found", False)):
            with self.subTest(error), mock.patch.object(mod, "sync_playwright") as play, mock.patch("builtins.print"):
                play.return_value.start.return_value.chromium.launch_persistent_context.side_effect = RuntimeError(error)
                with self.assertRaises(RuntimeError) as raised:
                    _make_scraper()._browser()
                self.assertEqual(mod._is_transient(raised.exception), transient)

    def test_waking_from_sleep_does_not_count_as_stuck(self):
        class Stop(Exception):
            pass

        for slept, checks in ((30, 1), (3600, 0)):
            with self.subTest(slept=slept):
                scraper, clock = _make_scraper(), [1000.0]

                def sleep(seconds):
                    if clock[0] > 1000:
                        raise Stop
                    clock[0] += slept

                with mock.patch("time.sleep", sleep), mock.patch("time.monotonic", lambda: clock[0]), \
                        mock.patch.object(scraper, "_free_stuck_scan") as free, \
                        mock.patch.object(scraper, "_beat") as beat, mock.patch.object(scraper, "_save_errors", side_effect=Stop), \
                        mock.patch("traceback.print_exc"):
                    with self.assertRaises(Stop):
                        scraper._auto_refresh_loop()
                self.assertEqual((free.call_count, beat.call_count), (checks, 1 - checks))

    def test_a_page_that_answers_slowly_is_not_taken_for_stuck(self):
        import scraper as mod

        clock = [1000.0]

        class SlowPage(_Page):
            def goto(self, url, **kwargs):
                clock[0] += 60   # the longest a page may take to open
                raise RuntimeError("Timeout 60000ms exceeded.")

            def evaluate(self, script):
                clock[0] += 5
                return None

        class SlowScanPage(SlowPage):
            def goto(self, url, **kwargs):
                clock[0] += 60

        for name, page, run in (("scan", SlowScanPage([]), lambda s: s._scrape("demo", mod.normalize_job({"mode": "scan"}))),
                                ("videos", SlowPage([]), lambda s: s._update_videos("demo", ["1", "2"]))):
            with self.subTest(name), mock.patch("time.monotonic", lambda: clock[0]):
                _fresh_db(f"slow-{name}").add_channels(["demo"])
                scraper, beats = _make_scraper(), [clock[0]]
                scraper._browser = lambda page=page: _Context(page)
                with mock.patch.object(scraper, "_beat", lambda step=None, beats=beats: beats.append(clock[0])):
                    run(scraper)
                silent = max(b - a for a, b in zip(beats, [*beats[1:], clock[0]]))
                self.assertGreater(len(beats), 20)
                self.assertLess(silent, mod.STALL_AFTER)

    @unittest.skipUnless(sys.platform == "win32", "the tool ends its browser through PowerShell")
    def test_only_a_browser_with_the_tool_profile_is_found(self):
        import subprocess

        import scraper as mod

        folder = Path(tempfile.mkdtemp(prefix="kill-", dir=DATA))
        profile = folder / "hồ sơ (1)" / "browser_data"
        chrome = folder / "chrome.exe"   # any program will do: it is told from others by its name and command line
        shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "ping.exe", chrome)
        ping = Path(os.environ["SystemRoot"]) / "System32" / "ping.exe"

        def start(program, path, switch="--user-data-dir="):
            # ping refuses a path after the address, so the path goes in as the (ignored) program name.
            return subprocess.Popen(f'"{program}" -n 1000 127.0.0.1', executable=str(program)) if path is None else \
                subprocess.Popen(f'"{switch}{path}" -n 1000 127.0.0.1', executable=str(program))

        runs = {"own": start(chrome, profile), "sibling": start(chrome, f"{profile}2"),
                "copy": start(chrome, f"{profile} - Copy"), "more switches": start(chrome, f"{profile} --no-first-run"),
                "inside": start(chrome, profile / "x"), "none": start(chrome, None), "other program": start(ping, profile),
                "looking at the folder": start(chrome, profile, switch="")}
        try:
            with mock.patch.object(mod, "PROFILE_DIR", profile):
                found = mod._own_browsers()
            self.assertTrue(all(p.poll() is None for p in runs.values()))
            self.assertEqual({n for n, p in runs.items() if p.pid in found}, {"own", "more switches"})
            self.assertEqual(len(found), 2)
        finally:
            for p in runs.values():
                p.kill()
                p.wait()

    def test_captcha_check_does_not_hide_that_the_browser_is_gone(self):
        from scraper import Scraper

        class Gone:
            def __init__(self, text):
                self.text = text

            def locator(self, selector):
                raise RuntimeError(self.text)

        closed = Gone("Locator.count: Target page, context or browser has been closed")
        with self.assertRaises(RuntimeError):
            Scraper._has_captcha(closed)
        self.assertTrue(Scraper._has_captcha(closed, unsure=True))
        self.assertFalse(Scraper._has_captcha(Gone("Execution context was destroyed")))

    def test_a_browser_ended_by_the_tool_is_a_transient_error(self):
        from scraper import _is_transient

        for text in ("Page.evaluate: Target crashed", "Mouse.wheel: Target page, context or browser has been closed"):
            self.assertTrue(_is_transient(RuntimeError(text)), text)


class RetryTest(unittest.TestCase):
    def _run_one(self, name, failures):
        db = _fresh_db(name)
        db.add_channels(["demo"])
        scraper = _make_scraper()
        calls = []

        def scrape(key, job):
            calls.append(key)
            if len(calls) <= len(failures):
                raise failures[len(calls) - 1]
            db.set_status(key, "done", "")

        scraper._scrape = scrape
        scraper.enqueue(["demo"], {"mode": "scan", "limit": 3})
        self.assertTrue(_run_worker(scraper, lambda: db.get_channel("demo")["status"] in ("done", "error")))
        return calls, db.get_channel("demo")

    def test_transient_error_is_retried_then_succeeds(self):
        calls, channel = self._run_one("retry-ok", [RuntimeError("Timeout 30000ms exceeded")])
        self.assertEqual(len(calls), 2)
        self.assertEqual(channel["status"], "done")
        self.assertEqual(channel["last_scan_label"], "Quét 3 video gần nhất")
        self.assertIsNotNone(channel["last_scan_at"])

    def test_transient_error_gives_up_after_three_attempts(self):
        errors = [RuntimeError("net::ERR_CONNECTION_RESET")] * 3
        calls, channel = self._run_one("retry-fail", errors)
        self.assertEqual(len(calls), 3)
        self.assertEqual(channel["status"], "error")
        self.assertIn("đã thử 3 lần", channel["message"])

    def test_permanent_and_profile_errors_are_not_retried(self):
        from scraper import ProfileBusyError

        for name, error in (
            ("no-retry-missing", RuntimeError("Kênh không tồn tại")),
            ("no-retry-profile", ProfileBusyError("Hồ sơ trình duyệt đang bị giữ")),
        ):
            calls, channel = self._run_one(name, [error])
            self.assertEqual(len(calls), 1, name)
            self.assertEqual(channel["status"], "error", name)
            self.assertNotIn("đã thử", channel["message"], name)

    def test_profile_still_held_by_the_browser_the_tool_ended_is_retried(self):
        import scraper as mod

        for ago, tries in ((20, 2), (mod.STALL_AFTER + 1, 1)):
            with self.subTest(ago=ago), mock.patch.object(mod.Scraper, "_freed_at", time.monotonic() - ago):
                calls, _ = self._run_one(f"freed-{ago}", [mod.ProfileBusyError("Hồ sơ trình duyệt đang bị giữ")])
                self.assertEqual(len(calls), tries)


class InstanceLockTest(unittest.TestCase):
    def test_second_app_on_same_data_dir_is_refused(self):
        import subprocess

        import instance_lock

        data = Path(tempfile.mkdtemp(prefix="lock-", dir=DATA))
        held = instance_lock.acquire(data)
        try:
            probe = (
                "import sys, instance_lock\n"
                "try:\n"
                "    instance_lock.acquire(sys.argv[1])\n"
                "except instance_lock.AlreadyRunning as exc:\n"
                "    print('busy', exc)\n"
                "else:\n"
                "    print('acquired')\n"
            )
            out = subprocess.run(
                [sys.executable, "-c", probe, str(data)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=30,
                # The child process prints Vietnamese: force UTF-8 so the result does not depend on the machine/CI default encoding.
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
            ).stdout
            self.assertTrue(out.startswith("busy"), out)
            self.assertIn(f"PID {os.getpid()}", out)
        finally:
            held.release()
        again = instance_lock.acquire(data)
        again.release()
        self.assertFalse((data / instance_lock.PID_NAME).exists())


class ApiTest(unittest.TestCase):
    def _client(self, name):
        import app as appmod
        from fastapi.testclient import TestClient

        db = _fresh_db(name)
        scraper = _make_scraper()
        appmod.scraper = scraper
        return TestClient(appmod.app), db, scraper, appmod

    def test_ping_identifies_the_tool(self):
        client, *_ = self._client("api-ping")
        self.assertEqual(client.get("/api/ping").json(), {"app": "theo-doi-kenh-tiktok", "version": __import__("version").__version__})

    def test_add_list_and_refresh_channels(self):
        client, db, scraper, _ = self._client("api-channels")
        res = client.post("/api/channels", json={"text": "@Demo bad! https://www.tiktok.com/@Other",
                                                 "scan": {"mode": "quick"}})
        self.assertEqual(res.json(), {"added": ["demo", "other"], "existed": [], "invalid": ["bad!"]})
        self.assertEqual(scraper.jobs.qsize(), 2)
        listing = client.get("/api/channels").json()
        self.assertEqual([c["username"] for c in listing["channels"]], ["demo", "other"])
        self.assertEqual(listing["worker"], {"queue": 2, "current": None, "pause": None, "last": None,
                                             "batch": {"total": 2, "done": 0, "errors": 0, "eta": None}})
        # Channels not in the list are skipped; a job is required.
        res = client.post("/api/channels/refresh", json={"usernames": ["Demo", "ghost"], "job": {"mode": "scan"}})
        self.assertEqual(res.json(), {"queued": 1})
        self.assertEqual(client.post("/api/channels/refresh", json={"usernames": ["demo"]}).status_code, 422)

    def test_meta_delete_and_videos(self):
        client, db, scraper, _ = self._client("api-meta")
        db.add_channels(["demo"])
        client.post("/api/channels/meta", json={"usernames": ["DEMO"], "group_name": "A", "note": "n"})
        channel = client.get("/api/channels/demo/videos").json()["channel"]
        self.assertEqual((channel["group_name"], channel["note"]), ("A", "n"))
        self.assertEqual(client.get("/api/channels/ghost/videos").status_code, 404)
        self.assertEqual(client.post("/api/channels/delete", json={"usernames": ["demo"]}).json(), {"ok": True})
        self.assertIsNone(db.get_channel("demo"))

    def test_open_only_allows_tiktok_and_the_tool_itself(self):
        client, *_ = self._client("api-open")
        opened = []
        urls = [
            "https://www.tiktok.com/@a/video/1",
            "https://evil.example/",
            "file:///C:/Windows/System32/calc.exe",
            "http://127.0.0.1:8765/videos?u=a",
        ]
        with mock.patch("webbrowser.open_new_tab", opened.append):
            client.post("/api/open", json={"urls": urls})
        self.assertEqual(opened, [urls[0], urls[3]])

    def test_settings_roundtrip(self):
        client, *_ = self._client("api-settings")
        res = client.post("/api/settings", json={"show_browser": "1", "auto_refresh_minutes": 30})
        got = res.json()
        self.assertEqual((got["show_browser"], got["auto_refresh_minutes"]), ("1", "30"))
        self.assertEqual(client.get("/api/settings").json(), res.json())


class ExportTest(unittest.TestCase):
    def _client(self, name):
        import app as appmod
        from fastapi.testclient import TestClient

        db = _fresh_db(name)
        appmod.scraper = _make_scraper()
        return TestClient(appmod.app), db

    def test_channels_xlsx_has_vietnamese_columns(self):
        import io
        import re

        from openpyxl import load_workbook

        client, db = self._client("export-channels")
        db.add_channels(["demo", "other"])
        db.save_channel_info("demo", {"nickname": "Demo", "followers": 7, "verified": 1})
        db.finish_scan("demo", [_video("v1", play=10, digg=1)], full=False)
        res = client.get("/api/export/channels.xlsx?usernames=demo")
        self.assertEqual(res.status_code, 200)
        self.assertRegex(res.headers["content-disposition"], r'filename="kenh_tiktok_\d{8}_\d{4}\.xlsx"')
        sheet = load_workbook(io.BytesIO(res.content)).active
        rows = [[cell.value for cell in row] for row in sheet.iter_rows()]
        self.assertEqual(len(rows), 2)
        head = rows[0]
        self.assertEqual(len(head), 25)
        self.assertEqual(head[:4], ["Username", "Tên kênh", "Link", "Follow"])
        row = dict(zip(head, rows[1]))
        self.assertEqual(row["Link"], "https://www.tiktok.com/@demo")
        self.assertEqual(row["Follow"], 7)
        self.assertEqual(row["Tick xanh"], "Có")
        self.assertIn(row["Riêng tư"], (None, ""))
        self.assertEqual(row["Video đã quét"], 1)
        self.assertEqual(row["Tỷ lệ tương tác %"], 10.0)
        self.assertTrue(re.match(r"\d\d/\d\d/\d{4} \d\d:\d\d", row["Cập nhật lúc"]))

    def test_csv_matches_xlsx_and_neutralises_formulas(self):
        import csv
        import io

        from openpyxl import load_workbook

        client, db = self._client("export-csv")
        db.add_channels(["demo"])
        videos = [
            _video("v1", 1_700_000_001, 100, description="=SUM(A1)", music="@mix"),
            _video("v2", 1_700_000_002, -7, description='Xin chào, "Việt"\nNam', music="-x"),
            _video("v3", 1_700_000_003, 0, description="+1 ok", music=" \t=1+1"),
            _video("v4", 1_700_000_004, 0, description="a; =1+1;b=2; c-d", music="a\n=1+1\r\n@b"),
            _video("v5", 1_700_000_005, 0, description='a;"=1+1;b', music='a\n "=1+1;'),
        ]
        db.finish_scan("demo", videos, full=False)

        res = client.get("/api/export/videos/demo.csv")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.headers["content-type"].startswith("text/csv"))
        self.assertRegex(res.headers["content-disposition"], r'filename="video_demo_\d{8}_\d{4}\.csv"')
        self.assertTrue(res.content.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"), newline="")))

        sheet = load_workbook(io.BytesIO(client.get("/api/export/videos/demo.xlsx").content)).active
        xlsx = [[cell.value for cell in row] for row in sheet.iter_rows()]
        self.assertEqual(rows[0], xlsx[0])
        self.assertEqual(rows[0][:2], ["Link", "Mô tả"])
        self.assertEqual([row[0].rsplit("/", 1)[-1] for row in rows[1:]], ["v5", "v4", "v3", "v2", "v1"])
        by_id = {row[0].rsplit("/", 1)[-1]: row for row in rows[1:]}
        self.assertEqual(by_id["v1"][1], "'=SUM(A1)")
        self.assertEqual(by_id["v1"][11], "'@mix")
        self.assertEqual(by_id["v2"][1], 'Xin chào, "Việt"\nNam')
        self.assertEqual(by_id["v2"][11], "'-x")
        self.assertEqual(by_id["v2"][4], "-7")
        self.assertEqual(by_id["v3"][1], "'+1 ok")
        self.assertEqual(by_id["v3"][11], "' \t=1+1")   # leading blanks do not stop a formula
        # Excel may split at `;` and at line breaks inside the text.
        self.assertEqual(by_id["v4"][1], "a;' =1+1;b=2; c-d")
        self.assertEqual(by_id["v4"][11], "a\n'=1+1\r\n'@b")
        self.assertEqual((by_id["v5"][1], by_id["v5"][11]), ('a;\'"=1+1;b', 'a\n\' "=1+1;'))
        split = csv.reader(io.StringIO(res.content.decode("utf-8-sig"), newline=""), delimiter=";")
        self.assertEqual([c for row in split for c in row if c.strip().startswith(("=", "+", "-", "@"))], [])

    def test_unknown_channel_is_404(self):
        client, _ = self._client("export-404")
        self.assertEqual(client.get("/api/export/videos/nobody.csv").status_code, 404)
        self.assertEqual(client.get("/api/export/videos/nobody.xlsx").status_code, 404)


if __name__ == "__main__":
    unittest.main()


class StaticAssetsTest(unittest.TestCase):
    """Static pages must not point to missing files (logo, script) or unexpected external links."""

    def test_referenced_static_files_exist(self):
        import re
        static = Path(__file__).resolve().parent.parent / "static"
        for page in ("index.html", "videos.html"):
            html = (static / page).read_text(encoding="utf-8")
            for ref in re.findall(r'(?:src|href)="/static/([^"]+)"', html):
                self.assertTrue((static / ref).is_file(), f"{page} points to /static/{ref}, which does not exist")

    def test_external_links_only_to_project_repo(self):
        import re
        static = Path(__file__).resolve().parent.parent / "static"
        for page in ("index.html", "videos.html"):
            html = (static / page).read_text(encoding="utf-8")
            for url in re.findall(r'href="(https?://[^"]+)"', html):
                self.assertTrue(url.startswith("https://github.com/huuhungn/ttwatch"), url)
