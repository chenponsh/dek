#!/bin/sh
# Read-only production smoke check.  It deliberately stops before any reviewer
# decision, ingestion, publication, activation, restart, or file mutation.
set -eu

fail() {
  echo "RUNTIME CHECK FAILED: $*" >&2
  exit 1
}

for unit in nginx.service dek-web.service dek-review.service dek-qa.service \
            dek-source-ingest.timer dek-operational-backup.timer \
            dek-review-publish-manual.path dek-source-ingest-manual.path; do
  test "$(systemctl is-active "$unit")" = active || fail "$unit is not active"
done

for unit in dek-web.service dek-review.service dek-qa.service \
            dek-source-ingest.timer dek-operational-backup.timer \
            dek-review-publish-manual.path dek-source-ingest-manual.path; do
  test "$(systemctl is-enabled "$unit")" = enabled || fail "$unit is not enabled"
done

web_ready=$(curl --noproxy '*' --fail --silent --show-error https://regkb.chenponai.com/__ready)
test "$web_ready" = '{"status":"ready","oauth_callback":"https://regkb.chenponai.com/auth/callback"}' \
  || fail "knowledge website readiness response is invalid"

review_ready=$(curl --noproxy '*' --fail --silent --show-error https://regkb.chenponai.com/review/__ready)
test "$review_ready" = '{"status":"ready","login_bounce":"https://regkb.chenponai.com/auth/bounce"}' \
  || fail "review readiness response is invalid"

bundle=/var/lib/dek-review/input/repository.bundle
test -f "$bundle" || fail "review repository bundle is missing"

# Check the complete parent-to-file DAC chain using the real service identities.
# A child can have the correct reader group and still be unreachable when a
# shared parent loses execute permission, which previously broke publication.
runuser -u dek-source-ingest -- test -w /var/lib/dek-review/input \
  || fail "source ingestion cannot traverse to the review input"
# dek-suggest runs as dek-qa with dek-review-input added by its unit.  Supply
# both child-read and parent-traverse groups here without granting either to
# the long-running QA service.
runuser -u dek-qa -g dek-review-traverse -G dek-review-input -- test -r "$bundle" \
  || fail "suggestion service cannot traverse to the review bundle"
runuser -u dek-publisher -- test -r /var/lib/dek-review/decisions/decisions.jsonl \
  || fail "publisher cannot traverse to the review decisions"
runuser -u dek-publisher -- test -r /var/lib/dek-review/bundle-archive \
  || fail "publisher cannot traverse to the review bundle archive"
runuser -u dek-activator -- test -r /var/lib/dek-review/decisions/decisions.jsonl \
  || fail "activator cannot traverse to the review decisions"
runuser -u dek-publisher -- test -r /var/lib/dek-activate/outcomes \
  || fail "publisher cannot traverse to activation outcomes"
# dek-source-refresh adds dek-release-read in its unit; emulate that unit here.
runuser -u dek-source-ingest -g dek-source-ingest -G dek-release-read -- test -r /var/lib/dek-activate/control/active.json \
  || fail "snapshot refresh cannot traverse to active release metadata"
runuser -u dek-web -- test -r /var/lib/dek-activate/control/active.json \
  || fail "web service cannot traverse to active release metadata"
runuser -u dek-qa -- test -r /var/lib/dek-activate/control/active.json \
  || fail "QA service cannot traverse to active release metadata"
runuser -u dek-builder -- test -x /var/lib/dek-qa/venv/bin/python \
  || fail "builder cannot traverse to the QA virtual environment"

# The website and QA bot must resolve the same signed active generation and
# the knowledge index must still match the digest recorded by the activator.
/usr/bin/python3 - <<'PY'
import hashlib
import json
from pathlib import Path

active_path = Path("/var/lib/dek-activate/control/active.json")
active = json.loads(active_path.read_text(encoding="utf-8"))
release = Path("/var/lib/dek-activate/releases") / active["generation"]
if json.loads((release / "release.json").read_text(encoding="utf-8")) != active:
    raise SystemExit("RUNTIME CHECK FAILED: active and release metadata differ")
raw = (release / "dek-kb.json").read_bytes()
if hashlib.sha256(raw).hexdigest() != active["artifacts"]["dek-kb.json"]:
    raise SystemExit("RUNTIME CHECK FAILED: active knowledge index digest differs")
index = json.loads(raw)
documents = index.get("documents", [])
if index.get("metadata", {}).get("document_count") != len(documents):
    raise SystemExit("RUNTIME CHECK FAILED: knowledge index document count differs")
metadata = index.get("metadata", {})
git_update_count = sum(document.get("updated_at") is not None for document in documents)
if metadata.get("git_update_count", git_update_count) != git_update_count:
    raise SystemExit("RUNTIME CHECK FAILED: knowledge index Git update count differs")
try:
    builder_version = int(metadata.get("builder_version", 0))
except (TypeError, ValueError):
    raise SystemExit("RUNTIME CHECK FAILED: knowledge index builder version is invalid")
if documents and builder_version >= 5 and git_update_count == 0:
    raise SystemExit("RUNTIME CHECK FAILED: production index lost all Git update timestamps")
if documents and git_update_count == 0:
    print("RUNTIME WARNING: legacy index has no Git update timestamps; the next reviewed publication will repair it")
print(
    f"RUNTIME INDEX OK: sequence={active['sequence']} documents={len(documents)} "
    f"git_updates={git_update_count} builder={builder_version}"
)
PY

digest=$(sha256sum "$bundle" | cut -d' ' -f1)
clone=/var/lib/dek-review/clones/$digest
test -d "$clone/.git" || fail "review snapshot clone has no Git metadata"
# `git bundle verify` must run inside a Git repository.  Use the immutable
# snapshot clone that was created from this exact bundle instead of inheriting
# the smoke check caller's arbitrary working directory.
/usr/bin/git -c safe.directory="$clone" -C "$clone" bundle verify "$bundle" >/dev/null 2>&1 \
  || fail "review repository bundle is invalid"
/usr/bin/git -c safe.directory="$clone" -C "$clone" -c core.hooksPath=/dev/null -c credential.helper= \
  -c credential.interactive=never -c core.fsmonitor=false -c protocol.allow=never \
  rev-parse --verify 'HEAD^{commit}' >/dev/null 2>&1 || fail "review snapshot clone cannot resolve HEAD"

# Backlog is an operational signal, not a service-readiness failure: business
# reviewers may intentionally leave drafts pending. Surface it together with
# source-specific ingestion alerts.
/usr/bin/python3 -B - "$clone" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from ingestion.automation.audit import audit_history

reports = sorted((root / "ingestion/logs").glob("source_ingest_*_report.json"))
if not reports:
    print("PIPELINE HEALTH: no structured ingestion report found")
else:
    report = json.loads(reports[-1].read_text(encoding="utf-8"))
    health = audit_history(root)
    statuses = health.get("rough_statuses") or {}
    pending = statuses.get("pending_review", 0)
    stale = len(health.get("stale_pending_over_7_days") or [])
    source_alerts = [
        alert for alert in report.get("alerts", [])
        if alert.startswith("source failure:")
    ]
    print(
        f"PIPELINE HEALTH: report={reports[-1].name} "
        f"pending_review={pending} stale_over_7_days={stale} "
        f"source_failures={len(source_alerts)}"
    )
    for alert in source_alerts:
        print(f"PIPELINE WARNING: {alert}")
PY

/usr/bin/python3 -I /opt/dek-publisher/app/deploy/readiness.py \
  --config /etc/dek-readiness.json \
  --hmac-key /var/lib/dek-readiness/marker-hmac-key \
  --validate-marker --marker /var/lib/dek-readiness/automation-ready \
  || fail "signed automation readiness marker is invalid"

/usr/bin/python3 -I /opt/dek-source-ingest/app/deploy/readiness.py \
  --config /etc/dek-readiness.json \
  || fail "live DNS, TLS, OAuth callback, or readiness check failed"

latest_backup=$(find /var/backups/dek-operational -mindepth 1 -maxdepth 1 -type d \
  -name 'dek-state-*' -printf '%f\n' | sort | tail -1)
test -n "$latest_backup" || fail "no critical-state backup exists"
backup_path=/var/backups/dek-operational/$latest_backup
/usr/bin/python3 -I /opt/dek-review/app/deploy/tools/backup_critical_state.py \
  --verify "$backup_path" >/dev/null || fail "latest critical-state backup failed integrity verification"
now=$(date +%s)
backup_time=$(stat -c %Y "$backup_path")
test $((now - backup_time)) -le 129600 || fail "latest critical-state backup is older than 36 hours"
echo "BACKUP OK: $latest_backup integrity verified"

echo "RUNTIME CHECK OK: services, public endpoints, review Git snapshot, and readiness gates"
