import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from deploy.tools.backup_critical_state import FileSpec, archived_review_files, create_backup, verify


class CriticalStateBackupTests(unittest.TestCase):
    def test_backup_is_integrity_bound_and_sqlite_consistent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plain = root / "decisions.jsonl"
            lock = root / "decisions.jsonl.lock"
            database = root / "history.sqlite3"
            plain.write_text('{"decision":"one"}\n', encoding="utf-8")
            lock.touch()
            connection = sqlite3.connect(database)
            connection.execute("create table messages(value text)")
            connection.execute("insert into messages values ('hello')")
            connection.commit()
            connection.close()
            snapshot = create_backup(
                root / "backups",
                (
                    FileSpec("review/decisions.jsonl", plain, lock),
                    FileSpec("web/history.sqlite3", database, sqlite=True),
                ),
                now=datetime(2026, 12, 3, 2, 30, tzinfo=timezone.utc),
            )
            verify(snapshot)
            copied = sqlite3.connect(snapshot / "web/history.sqlite3")
            self.assertEqual(copied.execute("select value from messages").fetchone(), ("hello",))
            copied.close()
            metadata = json.loads((snapshot / "metadata.json").read_text())
            self.assertFalse(metadata["secrets_included"])
            self.assertEqual(metadata["schema_version"], 2)

    def test_review_archives_are_discovered_and_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            decisions = root / "decisions"; state = root / "state"
            decisions.mkdir(); state.mkdir()
            decision_archive = decisions / "decisions.jsonl.archive-20261206T010203Z"
            label_archive = state / "reviewer-labels.jsonl.archive-before-reset"
            decision_archive.write_text('{"decision":"old"}\n', encoding="utf-8")
            label_archive.write_text('{"reviewer":"old"}\n', encoding="utf-8")
            (decisions / "ignored.txt").write_text("ignored", encoding="utf-8")

            specs = archived_review_files(decisions, state)
            self.assertEqual(len(specs), 2)
            snapshot = create_backup(
                root / "backups", specs,
                now=datetime(2026, 12, 6, 2, 30, tzinfo=timezone.utc),
            )
            verify(snapshot)
            self.assertEqual(
                (snapshot / "review/decision-archives" / decision_archive.name).read_bytes(),
                decision_archive.read_bytes(),
            )
            self.assertEqual(
                (snapshot / "review/label-archives" / label_archive.name).read_bytes(),
                label_archive.read_bytes(),
            )

    def test_verify_detects_tampering(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "state.json"
            source.write_text("one", encoding="utf-8")
            snapshot = create_backup(
                root / "backups",
                (FileSpec("state.json", source),),
                now=datetime(2026, 12, 3, 2, 30, tzinfo=timezone.utc),
            )
            (snapshot / "state.json").write_text("two", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
                verify(snapshot)


if __name__ == "__main__":
    unittest.main()
