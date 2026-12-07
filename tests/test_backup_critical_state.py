import json
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from deploy.tools.backup_critical_state import FileSpec, archived_review_files, create_backup, verify, verify_restore
from web.review_records import decision_mac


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
            self.assertEqual(metadata["schema_version"], 3)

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

    def test_restore_check_opens_every_state_format_and_validates_decision_mac(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            key = root / "decision-key"
            key.write_bytes(b"k" * 32)
            queue = root / "decisions.jsonl"
            record = {"record_type": "decision", "decision_id": "one"}
            record["decision_mac"] = decision_mac(record, key.read_bytes())
            queue.write_text(json.dumps(record) + "\n", encoding="utf-8")
            labels = root / "labels.jsonl"
            labels.write_text('{"decision_id":"one","reviewer":"同事"}\n', encoding="utf-8")
            source_requests = root / "source-requests.jsonl"
            source_requests.write_text('{"record_type":"source_request_event"}\n', encoding="utf-8")
            summary = root / "summary.json"; summary.write_text("{}\n", encoding="utf-8")
            shared = root / "shared.json"; shared.write_text("{}\n", encoding="utf-8")
            active = root / "active.json"; active.write_text("{}\n", encoding="utf-8")
            database = root / "history.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute("create table messages(value text)")
            connection.commit(); connection.close()
            repository = root / "repository"; repository.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repository, check=True)
            (repository / "README.md").write_text("restorable\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repository, check=True)
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-qm", "seed"],
                cwd=repository, check=True,
            )
            bundle = root / "repository.bundle"
            subprocess.run(["git", "bundle", "create", str(bundle), "main"], cwd=repository, check=True)
            snapshot = create_backup(
                root / "backups",
                (
                    FileSpec("review/decisions.jsonl", queue),
                    FileSpec("review/reviewer-labels.jsonl", labels),
                    FileSpec("review/repository.bundle", bundle),
                    FileSpec("review/source-ingest-summary.json", summary),
                    FileSpec("review/source-requests.jsonl", source_requests),
                    FileSpec("web/chat-history.sqlite3", database, sqlite=True),
                    FileSpec("web/shared-documents.json", shared),
                    FileSpec("activate/active.json", active),
                ),
                now=datetime(2026, 12, 6, 3, 30, tzinfo=timezone.utc),
            )
            result = verify_restore(snapshot, key)
            self.assertEqual((result["decisions"], result["labels"], result["source_requests"]), (1, 1, 1))
            self.assertRegex(result["commit"], r"^[0-9a-f]{40}$")
            wrong_key = root / "wrong-key"; wrong_key.write_bytes(b"x" * 32)
            with self.assertRaisesRegex(RuntimeError, "signature check failed"):
                verify_restore(snapshot, wrong_key)


if __name__ == "__main__":
    unittest.main()
