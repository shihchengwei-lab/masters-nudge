from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from masters_nudge.contracts import SessionRef, ToolFault
from masters_nudge.storage import AUDIT_LIMIT, JOURNAL_MAX_BYTES, Journal, recent_nudges


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session = SessionRef("s", "host-turn", str(self.root))

    def test_existing_v1_rows_survive_additive_upgrade(self):
        from masters_nudge.storage import SCHEMA
        from contextlib import closing
        with closing(sqlite3.connect(self.root / "feedback.sqlite3")) as db, db:
            for sql in SCHEMA:
                db.execute(sql)
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO recent_reviews VALUES(1,0,'a','r',1,2,'fault','workspace',0,'model')")
            db.execute("INSERT INTO work_rounds VALUES('s','host-turn','r','g','q','{}',9999999999,NULL,0,0)")
        old = recent_nudges(self.root)
        journal = Journal(self.root)
        self.assertEqual(journal.recent(), old)
        attempt, task = journal.begin(self.session)
        self.assertEqual(task["read_failures"], 0)
        journal.finish(self.session, attempt, task, "insufficient", reason="insufficient")
        self.assertEqual(Journal(self.root).recent()[-1], old[0])

    def test_summary_failure_does_not_undo_the_result_or_its_quota(self):
        journal = Journal(self.root)
        journal.start_round(self.session, "task")
        with mock.patch.object(journal, "_record", side_effect=sqlite3.OperationalError("audit unavailable")):
            for _ in range(2):
                attempt, task = journal.begin(self.session)
                self.assertTrue(journal.finish(self.session, attempt, task, "silence"))
            self.assertIsNone(journal.begin(self.session))
        self.assertEqual(journal.recent(), [])
        journal.start_round(self.session, "next prompt")
        self.assertIsNotNone(journal.begin(self.session))

    def test_summary_overwrite_and_expiry_keep_storage_bounded(self):
        journal = Journal(self.root)
        recorded = []
        sizes = []
        for index in range(AUDIT_LIMIT * 3):
            session = SessionRef(str(index), "t", str(self.root))
            with mock.patch("masters_nudge.storage.ROUND_IDLE_SEC", 10):
                with mock.patch("masters_nudge.storage.time.time", return_value=index * 11):
                    journal.start_round(session, "task")
                    attempt, task = journal.begin(session)
                    self.assertTrue(journal.finish(session, attempt, task, "silence"))
                    recorded.append(attempt)
            if (index + 1) % AUDIT_LIMIT == 0:
                sizes.append(journal.path.stat().st_size)
        self.assertEqual([item["id"] for item in journal.recent(AUDIT_LIMIT)], recorded[-AUDIT_LIMIT:][::-1])
        self.assertLessEqual(sizes[-1] - sizes[-2], 4096)
        with journal.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM work_rounds").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM work_reviews").fetchone()[0], 0)

    def test_prompt_burst_preserves_first_task_and_expiry(self):
        journal = Journal(self.root)
        with mock.patch("masters_nudge.storage.capture_file_baseline", return_value={"original": True}), \
                mock.patch("masters_nudge.storage.time.time", return_value=100):
            journal.start_round(self.session, "first")
            for i in range(256):
                journal.start_round(SessionRef(str(i), "t", str(self.root)), "chat")
            attempt, task = journal.begin(self.session)
            self.assertEqual((task["goal"], task["file_baseline"]), ("first", '{"original":true}'))
            journal.finish(self.session, attempt, task, "silence")
        with mock.patch("masters_nudge.storage.time.time", return_value=100 + 86401):
            with self.assertRaisesRegex(ToolFault, "找不到"):
                journal.begin(self.session)

    def test_review_limit_and_session_end_during_delivery(self):
        from masters_nudge.storage import capacity
        from masters_nudge.codex_adapter import CodexAdapter
        from types import SimpleNamespace
        journal = Journal(self.root)
        adapter = CodexAdapter(SimpleNamespace(journal=journal))
        with mock.patch("masters_nudge.storage.capture_file_baseline", return_value={}):
            sessions = [SessionRef(str(i), "t", str(self.root)) for i in range(65)]
            for session in sessions:
                journal.start_round(session, "task")
            jobs = [journal.begin(session) for session in sessions[:64]]
        with self.assertRaisesRegex(ToolFault, "已滿"):
            journal.begin(sessions[64])
        self.assertEqual(capacity(self.root)["recent_rejections"], {"review_capacity": 1})
        for session in sessions[:64]:
            adapter.process({"hook_event_name": "SessionEnd", "session_id": session.session_id})
        a, task = jobs[0]
        self.assertTrue(journal.finish(sessions[0], a, task, "feedback", feedback={"why": "ok"}))
        self.assertEqual(capacity(self.root)["reclaimable"], 0)
        self.assertTrue(journal.authorize_delivery(a))
        self.assertEqual(capacity(self.root)["unfinished"], 64)
        journal.delivered(a)
        self.assertEqual(capacity(self.root)["reclaimable"], 1)
        self.assertIsNotNone(journal.begin(sessions[64]))
        resumed = SessionRef("0", "again", str(self.root))
        journal.start_round(resumed, "next")
        with journal.connect() as db:
            row = journal._current(db, resumed)
            self.assertEqual((row["goal"], row["ended"]), ("task", 0))

    def test_storage_pressure_reclaims_closed_only_and_refusal_is_atomic(self):
        from masters_nudge.storage import capacity
        journal = Journal(self.root)
        journal.start_round(self.session, "first")
        a, task = journal.begin(self.session)
        journal.end_session("s")
        other = SessionRef("other", "t", str(self.root))
        with mock.patch("masters_nudge.storage.RESERVE_BYTES", JOURNAL_MAX_BYTES):
            for target in (other, self.session):
                with self.assertRaisesRegex(ToolFault, "儲存"):
                    journal.start_round(target, "new")
        self.assertEqual(capacity(self.root)["recent_rejections"], {"storage_capacity": 2})
        self.assertFalse(journal.cancelled(a))
        self.assertTrue(journal.finish(self.session, a, task, "silence"))
        with mock.patch("masters_nudge.storage._used_bytes", side_effect=[JOURNAL_MAX_BYTES, 1]):
            journal.start_round(other, "new")
        self.assertEqual(capacity(self.root)["sessions"], 1)
        self.assertIsNotNone(journal.begin(other))

    def test_full_legacy_database_cutover_rolls_back_then_can_review(self):
        path = self.root / "feedback.sqlite3"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        with db:
            max_pages = JOURNAL_MAX_BYTES // 4096
            db.execute("PRAGMA page_size=4096")
            db.execute(f"PRAGMA max_page_count={max_pages}")
            db.execute("CREATE TABLE attempts(payload BLOB)")
            db.execute("INSERT INTO attempts VALUES(zeroblob(?))", (120 * 1024 * 1024,))
            while db.execute("PRAGMA page_count").fetchone()[0] < max_pages:
                db.execute("INSERT INTO attempts VALUES(zeroblob(4050))")
            self.assertEqual(db.execute("PRAGMA freelist_count").fetchone()[0], 0)
        self.assertEqual(path.stat().st_size, JOURNAL_MAX_BYTES)
        self.assertEqual(recent_nudges(self.root), [])
        with mock.patch("masters_nudge.storage.SCHEMA", ("invalid SQL",)):
            with self.assertRaises(sqlite3.Error):
                Journal(self.root)
        self.assertGreater(db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
        db.close()

        journal = Journal(self.root)
        journal.start_round(self.session, "new prompt")
        attempt, task = journal.begin(self.session)
        self.assertTrue(journal.finish(self.session, attempt, task, "silence"))
        with journal.connect() as db:
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertGreater(db.execute("PRAGMA freelist_count").fetchone()[0], 0)
        self.assertEqual(journal.recent()[0]["outcome"], "silence")
        self.assertEqual(path.stat().st_size, JOURNAL_MAX_BYTES)
