import unittest
from pathlib import Path


class SourceOnboardingDeploymentTests(unittest.TestCase):
    def test_probe_worker_is_networked_but_cannot_reach_sensitive_state(self):
        unit = Path("deploy/systemd/dek-source-probe.service").read_text(encoding="utf-8")
        self.assertIn("User=dek-source-probe", unit)
        self.assertIn("NoNewPrivileges=true", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("ReadWritePaths=/var/lib/dek-source-requests/state", unit)
        for path in ("/srv/projects/dek", "/var/lib/dek-review", "/var/lib/dek-publisher", "/var/lib/dek-git-auth"):
            self.assertIn(path, unit.split("InaccessiblePaths=", 1)[1])
        self.assertNotIn("git-credentials", unit)
        self.assertNotIn("review-decision-key", unit)

    def test_only_review_and_probe_users_share_source_request_state(self):
        users = Path("deploy/sysusers/dek-review-deploy.conf").read_text(encoding="utf-8")
        self.assertIn("m dek-review         dek-source-requests", users)
        self.assertIn("m dek-source-probe   dek-source-requests", users)
        self.assertNotIn("m dek-publisher      dek-source-requests", users)
        directories = Path("deploy/tmpfiles/dek-review-deploy.conf").read_text(encoding="utf-8")
        self.assertIn("d /var/lib/dek-source-requests/state 2770 root dek-source-requests -", directories)
        self.assertIn("d /var/lib/dek-source-requests/secrets 0700 root root -", directories)

    def test_review_confirmation_does_not_run_ingestion_or_publish_commands(self):
        code = Path("web/source_onboarding.py").read_text(encoding="utf-8")
        for forbidden in ("systemctl", "subprocess", "git ", "ingestion/automation/config.json"):
            self.assertNotIn(forbidden, code)
        worker = Path("web/source_worker.py").read_text(encoding="utf-8")
        self.assertNotIn("subprocess", worker)
        self.assertNotIn("git ", worker)

    def test_path_and_timer_both_target_the_bounded_worker(self):
        path = Path("deploy/systemd/dek-source-probe.path").read_text(encoding="utf-8")
        timer = Path("deploy/systemd/dek-source-probe.timer").read_text(encoding="utf-8")
        self.assertIn("PathModified=/var/lib/dek-source-requests/state/source-requests.jsonl", path)
        self.assertIn("Unit=dek-source-probe.service", path)
        self.assertIn("Unit=dek-source-probe.service", timer)


if __name__ == "__main__":
    unittest.main()
