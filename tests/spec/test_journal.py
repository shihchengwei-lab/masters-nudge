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

    def test_origin_is_scoped_and_history_is_bounded_and_expires(self):
        journal = Journal(self.root)
        other = SessionRef("other", "t", str(self.root))
        foreign = journal.start_round(other, "private")
        journal.start_round(other, "later")
        first = journal.start_round(self.session, "planning")
        ticket = journal.start_round(self.session, "continue")
        self.assertNotIn("private", journal.instructions(ticket))
        with self.assertRaises(ToolFault):
            journal.declare_task(ticket, foreign)
        journal.declare_task(ticket, first)
        for i in range(18):
            ticket = journal.start_round(self.session, f"new {i}")
        with self.assertRaises(ToolFault):
            journal.declare_task(ticket, first)
        with journal.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_origins WHERE session=?",
                                       (self.session.session_id,)).fetchone()[0], 16)
            db.execute("UPDATE work_rounds SET expires=0")
        with self.assertRaises(ToolFault):
            journal.declare_task(ticket, "new")
        with Journal(self.root).connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_origins").fetchone()[0], 0)

    def test_switch_back_preserves_the_new_work_from_a_mixed_prompt(self):
        journal = Journal(self.root)
        initial = journal.start_round(self.session, "first")
        mixed = journal.start_round(self.session, "start second, finish first")
        journal.declare_task(mixed, "new")
        journal.declare_task(mixed, initial)
        with self.assertRaises(ToolFault):
            journal.declare_task(mixed, mixed)
        later = journal.start_round(self.session, "continue second")
        journal.declare_task(later, mixed)
        journal.check_patch(self.session, "edit")
        attempt, task = journal.begin(self.session, patch_id="edit")
        self.assertEqual(task["goal"], "start second, finish first")
        journal.finish(self.session, attempt, task, "silence")

    @mock.patch("masters_nudge.storage.time.time", return_value=100)
    @mock.patch("masters_nudge.storage.capture_file_baseline", return_value={})
    def test_last_selected_origin_survives_the_seventeenth_entry_even_on_tied_clocks(self, capture, clock):
        journal = Journal(self.root)
        a = journal.start_round(self.session, "A")
        b = journal.start_round(self.session, "B")
        journal.declare_task(b, "new")
        journal.declare_task(b, a)
        current = journal.start_round(self.session, "C")
        options = journal.instructions(current)
        self.assertLess(options.index(a), options.index(b))
        for i in range(15):
            current = journal.start_round(self.session, str(i))
        self.assertIn(a, journal.instructions(current))
        self.assertNotIn(b, journal.instructions(current))
        journal.declare_task(current, a)

    def test_later_prompt_owns_capture_even_if_earlier_git_read_finishes_last(self):
        journal = Journal(self.root)
        for existing in (False, True):
            session = SessionRef(str(existing), "same-turn", str(self.root))
            if existing:
                journal.start_round(session, "prior")
            def overlap(_):
                with mock.patch("masters_nudge.storage.capture_file_baseline", return_value={}):
                    journal.start_round(session, "later")
                return {}
            with mock.patch("masters_nudge.storage.capture_file_baseline", side_effect=overlap):
                with self.assertRaisesRegex(ToolFault, "superseded"):
                    journal.start_round(session, "earlier")
            with journal.connect() as db:
                self.assertEqual(journal._current(db, session)["request"], "later")

    def test_failed_prompt_cannot_reuse_bound_task_or_permit_in_same_turn(self):
        journal = Journal(self.root)
        for request in ["x" * 65537, "over capacity", None]:
            ticket = journal.start_round(self.session, "portfolio")
            journal.declare_task(ticket, "new")
            journal.check_patch(self.session, "earlier")
            with mock.patch("masters_nudge.storage.RESERVE_BYTES", JOURNAL_MAX_BYTES):
                with self.assertRaises(ToolFault):
                    journal.start_round(self.session, request)
            self.assertFalse(journal.is_current_round(self.session, ticket))
            with self.assertRaises(ToolFault):
                journal.declare_task(ticket, "new")
            journal.check_patch(self.session, "later")
            with journal.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM patch_permits").fetchone()[0], 0)
            for call in ("earlier", "later"):
                with self.assertRaisesRegex(ToolFault, "superseded"):
                    journal.begin(self.session, patch_id=call)

    def test_refused_switch_keeps_prior_binding_and_permit_without_copying_snapshot(self):
        journal = Journal(self.root)
        first = journal.start_round(self.session, "portfolio")
        ticket = journal.start_round(self.session, "ztunnel")
        journal.declare_task(ticket, "new")
        journal.check_patch(self.session, "accepted")
        with mock.patch("masters_nudge.storage.RESERVE_BYTES", JOURNAL_MAX_BYTES):
            with self.assertRaisesRegex(ToolFault, "capacity"):
                journal.declare_task(ticket, first)
            journal.check_patch(self.session, "refused")
        with journal.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM task_origins WHERE origin=?", (ticket,)).fetchone())
        self.assertIsNone(journal.begin(self.session, patch_id="refused"))
        attempt, task = journal.begin(self.session, patch_id="accepted")
        self.assertEqual((task["assignment"], task["goal"]), ("new", "ztunnel"))
        journal.finish(self.session, attempt, task, "silence")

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
        self.assertEqual((task["assignment"], task["goal"], task["file_baseline"]), (None, "q", "{}"))
        journal.finish(self.session, attempt, task, "insufficient", reason="insufficient")
        self.assertEqual(Journal(self.root).recent()[-1], old[0])

    def test_v070_upgrade_does_not_duplicate_long_requests_before_recovery(self):
        from contextlib import closing
        from masters_nudge.storage import SCHEMA
        path = self.root / "feedback.sqlite3"
        request = "q" * (60 * 1024)
        count = 1800
        with closing(sqlite3.connect(path)) as db, db:
            for statement in SCHEMA:
                db.execute(statement)
            db.execute("ALTER TABLE work_rounds ADD COLUMN read_failures INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE work_rounds ADD COLUMN ended INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE recent_reviews ADD COLUMN diagnostics TEXT")
            db.execute("PRAGMA user_version=1")
            db.executemany(
                """INSERT INTO work_rounds VALUES(?,'t',?,'old',?,'{"files":[]}',9999999999,NULL,0,0,0,0)""",
                ((str(i), f"origin{i}", request) for i in range(count)),
            )
        self.assertLess(path.stat().st_size, JOURNAL_MAX_BYTES)
        self.assertGreater(count * len(request) * 2, JOURNAL_MAX_BYTES)
        Journal(self.root)
        journal = Journal(self.root)
        session = SessionRef("0", "t", str(self.root))
        ticket = journal.start_round(session, "continue")
        journal.declare_task(ticket, "origin0")
        journal.check_patch(session, "p")
        attempt, task = journal.begin(session, patch_id="p")
        self.assertEqual((task["goal"], task["file_baseline"]), (request, "{}"))
        journal.finish(session, attempt, task, "silence")
        with journal.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM work_rounds").fetchone()[0], count)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertLessEqual(path.stat().st_size, JOURNAL_MAX_BYTES)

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
            self.assertEqual((journal._goal(row), row["ended"]), ("next", 0))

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
                if target == other:
                    self.assertFalse(journal.cancelled(a))
        self.assertEqual(capacity(self.root)["recent_rejections"], {"storage_capacity": 2})
        # Rejecting a different session preserves this review. A new prompt in this
        # session supersedes it even when storage cannot admit the replacement.
        self.assertTrue(journal.cancelled(a))
        self.assertFalse(journal.finish(self.session, a, task, "silence"))
        with journal.connect() as db:
            self.assertEqual(journal._current(db, self.session)["request"], "first")
        with mock.patch("masters_nudge.storage._used_bytes", side_effect=[JOURNAL_MAX_BYTES, 1, 1]):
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
