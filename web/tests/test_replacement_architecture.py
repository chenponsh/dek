import hashlib
import io
import json
import os
import re
import base64
import stat
import tempfile
import unittest
import shutil
import subprocess
import threading
import fcntl
from contextlib import redirect_stderr
from pathlib import Path, PurePosixPath
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

from deploy.activator import ActivationError, Activator, ActivatorConfig, file_digest, atomic_json as activator_atomic_json
from deploy.activator_entrypoint import order_candidates_by_ancestry
from deploy.release_bundle import BundleBuilder, BundleError, ReleasePublisher
from deploy.readiness import ReadinessError, validate_configuration
from qa.dek_qa.index import build_index
from qa.dek_qa.mcp_server import ActiveIndex
from web.app import ActiveSite, KnowledgeApp
from web.auth import sign_claim
from web.tests.test_app import FakeGateway
from web.review import IsolatedReviewClone, MemoryFormNonceStore
from deploy.builder_entrypoint import build_atomically, main as builder_main
from deploy.publisher_entrypoint import process_decision
from deploy.publisher_entrypoint import process_records


def atomic_json(path: Path, value: dict) -> None:
    temporary = path.with_name(".new")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, path)


class LiveGenerationSliceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.releases = self.root / "releases"
        self.releases.mkdir()
        self.active = self.root / "active.json"
        self.secret = b"0123456789abcdef0123456789abcdef"
        self.token = sign_claim({"user_id":"u1", "display_name":"u", "kbot_allowed":True, "exp":2000000000}, self.secret)

    def tearDown(self): self.temp.cleanup()

    def release(self, name: str, text: str) -> dict:
        release = self.releases / name
        (release / "site/wiki").mkdir(parents=True)
        (release / "site/wiki/a.html").write_text(text, encoding="utf-8")
        (release / "site/index.html").write_text(text, encoding="utf-8")
        vault = self.root / ("vault-" + name)
        (vault / "wiki").mkdir(parents=True)
        (vault / "wiki/a.md").write_text(f"---\nquestion: {text}\n---\n\n{text}\n", encoding="utf-8")
        build_index(vault, release / "dek-kb.json")
        index_digest = hashlib.sha256((release / "dek-kb.json").read_bytes()).hexdigest()
        web_digest = hashlib.sha256((release / "site/index.html").read_bytes()).hexdigest()
        metadata = {"schema_version":2, "sequence":1 if name == "g1" else 2,
                    "nonce":"nonce-" + name + "-12345678", "generation":name,
                    "previous_generation":None if name == "g1" else "g1",
                    "commit":"1"*40, "tree":"2"*40, "bundle_sha256":"3"*64,
                    "artifacts":{"dek-kb.json":index_digest, "site/index.html":web_digest}}
        (release / "release.json").write_text(json.dumps(metadata), encoding="utf-8")
        (release / "release.lock").touch()
        return metadata

    def test_web_reads_active_once_per_request_and_switches_without_restart(self):
        one = self.release("g1", "one"); two = self.release("g2", "two")
        atomic_json(self.active, one)
        app = KnowledgeApp(ActiveSite(self.active, self.releases), FakeGateway(), self.secret, clock=lambda:1900000000)
        def call():
            status=[]
            body=b"".join(app({"PATH_INFO":"/wiki/a.html", "QUERY_STRING":"", "HTTP_COOKIE":"dek_session="+self.token,
                               "wsgi.input":io.BytesIO(b""), "CONTENT_LENGTH":"0"}, lambda s,h:status.append(s)))
            return status[0], body
        self.assertEqual(call(), ("200 OK", b"one"))
        atomic_json(self.active, two)
        self.assertEqual(call(), ("200 OK", b"two"))

    def test_cleanup_skips_release_pinned_by_inflight_web_request(self):
        one=self.release("g1","one"); atomic_json(self.active,one)
        pinned=ActiveSite(self.active,self.releases).pin()
        self.assertTrue(hasattr(pinned,"close"))
        os.utime(self.releases/"g1",(1,1))
        newer=self.releases/"newer"; newer.mkdir(); (newer/"release.lock").touch()
        future=dict(one); future["generation"]="g9"; future["previous_generation"]="g8"; future["nonce"]="nonce-g9-12345678"
        atomic_json(self.active,future)
        config=ActivatorConfig(build_inbox=self.releases,releases=self.releases,control=self.active.parent,journal=self.active.parent,outcomes=self.active.parent,spent=self.active.parent,active=self.active,retain=1)
        Activator(config,proof_reader=lambda k,e:dict(e)).cleanup()
        self.assertTrue((self.releases/"g1").exists())
        pinned.close()

    def test_qa_validates_complete_index_then_atomically_swaps_or_keeps_last_good(self):
        one = self.release("g1", "one"); two = self.release("g2", "two")
        atomic_json(self.active, one)
        live = ActiveIndex(self.active, self.releases)
        self.assertTrue(live.current().dek_kb_search("one"))
        atomic_json(self.active, two)
        self.assertTrue(live.refresh())
        self.assertTrue(live.current().dek_kb_search("two"))
        (self.releases / "g2/dek-kb.json").write_text("{}", encoding="utf-8")
        self.assertFalse(live.refresh())
        self.assertTrue(live.current().dek_kb_search("two"))

    def test_qa_concurrent_refresh_writes_one_valid_atomic_proof(self):
        one=self.release("g1","one"); atomic_json(self.active,one); proof=self.root/"proof.json"
        live=ActiveIndex(self.active,self.releases,proof); errors=[]
        def refresh_many():
            try:
                for _ in range(50): self.assertTrue(live.refresh())
            except Exception as exc: errors.append(exc)
        workers=[threading.Thread(target=refresh_many) for _ in range(8)]
        [item.start() for item in workers]; [item.join() for item in workers]
        self.assertEqual(errors,[]); self.assertEqual(json.loads(proof.read_text())["generation"],"g1")


class BundleBoundarySliceTests(unittest.TestCase):
    def test_activator_revalidates_complete_copied_target_before_activation(self):
        with tempfile.TemporaryDirectory() as temporary:
            config=ActivatorConfig.under(Path(temporary)); config.prepare()
            activator=Activator(config,proof_reader=lambda kind,expected:dict(expected))
            source=activator.test_release("copy-race",sequence=1)
            original=shutil.copytree
            def poisoned(*args,**kwargs):
                result=original(*args,**kwargs)
                if len(args)==2 and isinstance(args[0],Path):
                    (Path(args[1])/"site/run.py").write_text("bad")
                return result
            from unittest.mock import patch
            with patch("deploy.activator.shutil.copytree",side_effect=poisoned):
                with self.assertRaisesRegex(ActivationError,"executable content"):
                    activator.activate(source)
            self.assertFalse(config.active.exists())

    def test_final_generation_and_complete_artifacts_are_publisher_validated(self):
        key=Ed25519PrivateKey.generate()
        with tempfile.TemporaryDirectory() as temporary:
            package=Path(temporary)
            approval={"schema_version":2,"decision_id":"decision-12345678","decision_sha256":"1"*64,"nonce":"decision-12345678","origin":"https://github.com/chenponsh/dek.git","commit":"2"*40,"tree":"3"*40,"bundle_sha256":"4"*64}
            (package/"approval.json").write_text(json.dumps(approval))
            (package/"approval.sig").write_bytes(key.sign(b"dek-approved-bundle-v2\0"+json.dumps(approval,sort_keys=True,separators=(",",":")).encode()))
            (package/"site").mkdir(); (package/"site/index.html").write_text("ok"); (package/"dek-kb.json").write_text('{"version":4,"documents":[]}')
            artifacts={"dek-kb.json":hashlib.sha256((package/"dek-kb.json").read_bytes()).hexdigest(),"site/index.html":hashlib.sha256((package/"site/index.html").read_bytes()).hexdigest()}
            claim={**approval,"generation":"decision-12345678-decision-12345678","artifacts":artifacts}
            (package/"release.json").write_text(json.dumps(claim))
            publisher=object.__new__(ReleasePublisher); publisher.signing_key=key
            final=publisher.finalize(package)
            self.assertEqual(final["generation"],"decision-12345678-decision-12345678")
            self.assertEqual(final["artifacts"],artifacts)
            self.assertFalse((package/"release.sig").exists())
            self.assertEqual(json.loads((package/"release.json").read_text()),final)

    def test_publish_refuses_to_push_before_fixed_build_gate(self):
        key=Ed25519PrivateKey.generate(); publisher=object.__new__(ReleasePublisher); publisher.signing_key=key; publisher.origin="https://github.com/chenponsh/dek.git"
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(BundleError,"final release"):
                publisher.publish(Path(temporary))

    def test_review_snapshot_bundle_bytes_and_objects_are_reverified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); repo=root/"repo"; repo.mkdir(); subprocess.run(["git","init","-q"],cwd=repo,check=True)
            (repo/"a").write_text("x"); subprocess.run(["git","add","."],cwd=repo,check=True); subprocess.run(["git","-c","user.name=t","-c","user.email=t@invalid","commit","-qm","x"],cwd=repo,check=True)
            commit=subprocess.check_output(["git","rev-parse","HEAD"],cwd=repo,text=True).strip(); tree=subprocess.check_output(["git","rev-parse","HEAD^{tree}"],cwd=repo,text=True).strip()
            bundle=root/"snapshot.bundle"; subprocess.run(["git","bundle","create",str(bundle),"HEAD"],cwd=repo,check=True)
            digest=hashlib.sha256(bundle.read_bytes()).hexdigest()
            ReleasePublisher.verify_review_snapshot(bundle,commit,tree,digest)
            with self.assertRaisesRegex(BundleError,"snapshot bundle digest"):
                ReleasePublisher.verify_review_snapshot(bundle,commit,tree,"0"*64)

    def test_reviewer_archives_original_snapshot_bundle_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); repo=root/"repo"; repo.mkdir(); subprocess.run(["git","init","-q","-b","main"],cwd=repo,check=True)
            (repo/"a").write_text("x"); subprocess.run(["git","add","."],cwd=repo,check=True); subprocess.run(["git","-c","user.name=t","-c","user.email=t@invalid","commit","-qm","x"],cwd=repo,check=True)
            bundle=root/"repository.bundle"; subprocess.run(["git","bundle","create",str(bundle),"refs/heads/main"],cwd=repo,check=True)
            archive=root/"archive"
            source=IsolatedReviewClone(bundle,root/"clones",bundle_archive=archive)
            source.current()
            digest=hashlib.sha256(bundle.read_bytes()).hexdigest()
            self.assertEqual((archive/(digest+".bundle")).read_bytes(),bundle.read_bytes())

    def test_publish_pipeline_gates_on_build_and_retries_idempotently(self):
        calls=[]
        class MockPublisher:
            origin="https://github.com/chenponsh/dek.git"
            @staticmethod
            def verify_review_snapshot(bundle,commit,tree,digest): calls.append(("verify",bundle.name))
            def prepare_change(self,output,decision):
                output.mkdir(parents=True,exist_ok=False)
                (output/"approval.json").write_text(json.dumps({"decision_id":decision["decision_id"],"nonce":decision["decision_id"]}))
                calls.append(("prepare",decision["decision_id"]))
            def publish(self,package): calls.append(("publish",package.name))
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); approved=root/"approved"; approved.mkdir(); builds=root/"builds"; builds.mkdir(); archive=root/"archive"; archive.mkdir()
            archive_bundle=archive/"deadbeef.bundle"; archive_bundle.write_bytes(b"bundle")
            decision={"decision_id":"decision-12345678","snapshot_commit":"1"*40,"snapshot_tree":"2"*40,"snapshot_bundle_sha256":"deadbeef"}
            pub=MockPublisher()
            self.assertEqual(process_decision(pub,decision,approved,builds,archive),"wait")
            build=builds/"decision-12345678-decision-12345678"; build.mkdir(); (build/"release.json").write_text("{}")
            self.assertEqual(process_decision(pub,decision,approved,builds,archive),"pushed")
            self.assertEqual(process_decision(pub,decision,approved,builds,archive),"pushed")
            self.assertEqual(calls.count(("publish","decision-12345678-decision-12345678")),2)
            self.assertIn(("verify","deadbeef.bundle"),calls)
    def test_builder_crash_never_leaves_complete_target_and_retry_recovers(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); package=root/"package"; package.mkdir(); builds=root/"builds"; builds.mkdir(); target=builds/"release"
            class Builder:
                def __init__(self): self.fail=True
                def build(self,_package,output):
                    output.mkdir(); (output/"partial").write_text("x")
                    if self.fail: raise RuntimeError("crash")
                    (output/"release.json").write_text("{}")
            builder=Builder()
            with self.assertRaisesRegex(RuntimeError,"crash"): build_atomically(builder,package,target)
            self.assertFalse(target.exists())
            builder.fail=False; build_atomically(builder,package,target)
            self.assertTrue((target/"release.json").is_file()); self.assertFalse((builds/(".staging-"+target.name)).exists())
    def test_publisher_builder_use_signed_bundle_and_private_snapshot(self):
        self.assertTrue(callable(ReleasePublisher))
        self.assertTrue(callable(BundleBuilder))
        code = Path("deploy/release_bundle.py").read_text(encoding="utf-8")
        self.assertIn("git bundle", code)
        self.assertIn("private_snapshot", code)
        self.assertNotIn("shell=True", code)
        self.assertNotIn("worktree", code.lower())

    def test_builder_rejects_server_side_executable_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "site").mkdir()
            (output / "site/index.html").write_text("ok")
            (output / "site/run.py").write_text("bad")
            (output / "dek-kb.json").write_text("{}")
            with self.assertRaises(BundleError):
                BundleBuilder.validate_static_output(output)

    def test_builder_verifies_bundle_objects_and_runs_only_from_extracted_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); repo=root/"repo"; repo.mkdir()
            subprocess.run(["git","init","-q"],cwd=repo,check=True)
            (repo/"wiki").mkdir(); (repo/"wiki/a.md").write_text("---\nquestion: q\n---\n\na\n")
            (repo/"wiki/image.png").write_bytes(b"not index metadata")
            subprocess.run(["git","add","."],cwd=repo,check=True)
            subprocess.run(["git","-c","user.name=t","-c","user.email=t@invalid","commit","-qm","one"],cwd=repo,check=True)
            commit=subprocess.check_output(["git","rev-parse","HEAD"],cwd=repo,text=True).strip()
            tree=subprocess.check_output(["git","rev-parse","HEAD^{tree}"],cwd=repo,text=True).strip()
            package=root/"package"; package.mkdir(); bundle=package/"repository.bundle"
            subprocess.run(["git","bundle","create",str(bundle),"HEAD"],cwd=repo,check=True)
            approval={"schema_version":2,"decision_id":"decision-12345678","nonce":"nonce-12345678","origin":"https://github.com/chenponsh/dek.git",
                      "commit":commit,"tree":tree,"bundle_sha256":hashlib.sha256(bundle.read_bytes()).hexdigest()}
            canonical=b"dek-approved-bundle-v2\0"+json.dumps(approval,sort_keys=True,separators=(",",":")).encode()
            key=Ed25519PrivateKey.generate(); (package/"approval.json").write_text(json.dumps(approval)); (package/"approval.sig").write_bytes(key.sign(canonical))
            observed=[]; observed_updates={}
            def runner(command,*,cwd=None,**unused):
                observed.append((command,Path(cwd)))
                if "web.site" in command:
                    output=Path(command[command.index("--output")+1]); output.mkdir(parents=True); (output/"index.html").write_text("ok")
                if "qa.dek_qa.build_index" in command:
                    manifest=Path(command[command.index("--git-updates-manifest")+1])
                    observed_updates.update(json.loads(manifest.read_text()))
                    output=Path(command[command.index("--output")+1]); output.write_text('{"version":4,"documents":[]}')
                return b""
            output=root/"output"; BundleBuilder(key.public_key(),runner=runner).build(package,output)
            self.assertTrue(observed)
            self.assertTrue(all(path.name=="snapshot" for _,path in observed))
            self.assertFalse(any(path==repo for _,path in observed))
            self.assertIn("wiki/a.md", observed_updates)
            self.assertNotIn("wiki/image.png", observed_updates)
            self.assertTrue((output/"approval.sig").is_file())

    def test_reviewer_refreshes_its_own_clone_from_atomic_bundle(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); repo=root/"repo"; repo.mkdir(); bundle=root/"repository.bundle"
            subprocess.run(["git","init","-q","-b","main"],cwd=repo,check=True)
            (repo/"ingestion/rough").mkdir(parents=True); note=repo/"ingestion/rough/a.md"; note.write_text("one")
            subprocess.run(["git","add","."],cwd=repo,check=True); subprocess.run(["git","-c","user.name=t","-c","user.email=t@invalid","commit","-qm","one"],cwd=repo,check=True)
            subprocess.run(["git","bundle","create",str(bundle),"refs/heads/main"],cwd=repo,check=True)
            source=IsolatedReviewClone(bundle,root/"review-clones")
            first=source.current(); self.assertEqual((first/"ingestion/rough/a.md").read_text(),"one"); self.assertTrue((first/".git").is_dir())
            note.write_text("two"); subprocess.run(["git","add","."],cwd=repo,check=True); subprocess.run(["git","-c","user.name=t","-c","user.email=t@invalid","commit","-qm","two"],cwd=repo,check=True)
            replacement=root/"new.bundle"; subprocess.run(["git","bundle","create",str(replacement),"refs/heads/main"],cwd=repo,check=True); os.replace(replacement,bundle)
            second=source.current(); self.assertNotEqual(first,second); self.assertEqual((second/"ingestion/rough/a.md").read_text(),"two")

    def test_reviewer_rebuilds_a_cached_clone_if_git_metadata_disappears(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); repo=root/"repo"; repo.mkdir(); bundle=root/"repository.bundle"
            subprocess.run(["git","init","-q","-b","main"],cwd=repo,check=True)
            (repo/"ingestion/rough").mkdir(parents=True); (repo/"ingestion/rough/a.md").write_text("one")
            subprocess.run(["git","add","."],cwd=repo,check=True)
            subprocess.run(["git","-c","user.name=t","-c","user.email=t@invalid","commit","-qm","one"],cwd=repo,check=True)
            subprocess.run(["git","bundle","create",str(bundle),"refs/heads/main"],cwd=repo,check=True)
            source=IsolatedReviewClone(bundle,root/"review-clones")
            clone=source.current(); shutil.rmtree(clone/".git")
            rebuilt=source.current()
            self.assertEqual(rebuilt,clone)
            self.assertTrue((rebuilt/".git").is_dir())
            self.assertEqual((rebuilt/"ingestion/rough/a.md").read_text(),"one")

    def test_tmpfiles_never_age_cleans_inside_persistent_review_clones(self):
        tmpfiles=Path("deploy/tmpfiles/dek-review-deploy.conf").read_text(encoding="utf-8")
        self.assertRegex(tmpfiles,r"(?m)^d /var/lib/dek-review/clones 0700 dek-review dek-review -$")

    def test_release_readers_can_traverse_only_the_activation_root(self):
        tmpfiles=Path("deploy/tmpfiles/dek-review-deploy.conf").read_text(encoding="utf-8")
        self.assertRegex(tmpfiles,r"(?m)^d /var/lib/dek-activate 0710 dek-activator dek-release-read -$")
        self.assertRegex(tmpfiles,r"(?m)^d /var/lib/dek-activate/(journal|spent) 0700 dek-activator dek-activator -$")
        web=Path("deploy/systemd/dek-web.service").read_text(encoding="utf-8")
        self.assertIn("SupplementaryGroups=dek-release-read",web)


class ActivationSliceTests(unittest.TestCase):
    def test_reconcile_multiple_prepared_journals_rereads_active_and_freshly_proves_rollback(self):
        with tempfile.TemporaryDirectory() as temporary:
            config=ActivatorConfig.under(Path(temporary)); config.prepare(); calls=[]
            seed=Activator(config,proof_reader=lambda k,e:dict(e)); g1=seed.test_release("g1",sequence=1); seed.activate(g1)
            g2=seed.test_release("g2",sequence=2); m2=seed._validate_release(g2); previous=json.loads(config.active.read_text())
            atomic_json(config.active,m2)
            atomic_json(config.journal/"000-a.json",{"status":"prepared","requested":m2,"previous":previous,"recorded_at":1})
            atomic_json(config.journal/"001-b.json",{"status":"prepared","requested":previous,"previous":None,"recorded_at":2})
            def proof(kind,expected):
                calls.append((kind,expected["generation"]))
                if expected["generation"]=="g2": raise ActivationError("fail new")
                return dict(expected)
            Activator(config,proof_reader=proof).reconcile()
            self.assertEqual(json.loads(config.active.read_text())["generation"],"g1")
            self.assertGreaterEqual(calls.count(("web","g1")),1)
            self.assertGreaterEqual(calls.count(("qa","g1")),1)

    def test_journal_precedes_atomic_switch_and_fresh_proofs_are_required(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = ActivatorConfig.under(root)
            config.prepare()
            calls=[]
            activator = Activator(config, proof_reader=lambda kind, expected: calls.append((kind, expected["nonce"])) or dict(expected))
            first = activator.test_release("g1", sequence=1)
            activator.activate(first)
            self.assertEqual(json.loads(config.active.read_text())["generation"], "g1")
            self.assertEqual([item[0] for item in calls], ["web", "qa"])
            journals = list(config.journal.glob("*.json"))
            self.assertTrue(journals)
            self.assertEqual(json.loads(journals[0].read_text())["status"], "succeeded")

    def test_unknown_third_generation_stops_rollback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); config = ActivatorConfig.under(root); config.prepare()
            activator = Activator(config, proof_reader=lambda kind, expected: dict(expected))
            activator.activate(activator.test_release("g1", sequence=1))
            bad = activator.test_release("g2", sequence=2)
            def proof(kind, expected):
                if expected["generation"] == "g2":
                    atomic_json(config.active, {**expected, "generation":"g3", "nonce":"nonce-g3-12345678"})
                    raise ActivationError("probe failed")
                return dict(expected)
            activator.proof_reader = proof
            with self.assertRaisesRegex(ActivationError, "unknown third generation"):
                activator.activate(bad)
            self.assertEqual(json.loads(config.active.read_text())["generation"], "g3")

    def test_hostile_symlink_and_spent_nonce_replay_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            config=ActivatorConfig.under(Path(temporary)); config.prepare()
            activator=Activator(config,proof_reader=lambda kind,expected:dict(expected))
            release=activator.test_release("good",sequence=1); activator.activate(release)
            with self.assertRaisesRegex(ActivationError,"spent nonce"): activator.activate(release)
            hostile=activator.test_release("hostile",sequence=2)
            (hostile/"dek-kb.json").unlink(); (hostile/"dek-kb.json").symlink_to("/etc/passwd")
            with self.assertRaisesRegex(ActivationError,"unsafe entry"): activator.activate(hostile)

    def test_failed_new_proofs_restore_and_freshly_prove_old_generation(self):
        with tempfile.TemporaryDirectory() as temporary:
            config=ActivatorConfig.under(Path(temporary)); config.prepare(); calls=[]
            def proof(kind,expected):
                calls.append((kind,expected["generation"]))
                if expected["generation"]=="g2": raise ActivationError("new failed")
                return dict(expected)
            activator=Activator(config,proof_reader=proof)
            activator.activate(activator.test_release("g1",sequence=1)); calls.clear()
            with self.assertRaisesRegex(ActivationError,"old generation restored"): activator.activate(activator.test_release("g2",sequence=2))
            self.assertEqual(json.loads(config.active.read_text())["generation"],"g1")
            self.assertIn(("web","g1"),calls); self.assertIn(("qa","g1"),calls)


class DeploymentContractTests(unittest.TestCase):
    def test_root_operational_backup_is_offline_and_capability_bounded(self):
        unit = Path("deploy/ops-systemd/dek-operational-backup.service").read_text(encoding="utf-8")
        self.assertIn("User=root", unit)
        self.assertIn("CapabilityBoundingSet=CAP_DAC_READ_SEARCH", unit)
        self.assertIn("AmbientCapabilities=CAP_DAC_READ_SEARCH", unit)
        self.assertIn("RestrictAddressFamilies=AF_UNIX", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertNotIn("/var/lib/dek-review/secrets", unit)
        self.assertNotIn("/var/lib/dek-web/secrets", unit)

    def test_obsolete_privileged_candidates_are_absent(self):
        for path in ("deploy/stage_a.py", "deploy/stage_a_inventory.py", "deploy/deployment_controller.py",
                     "deploy/deployment-controller.json", "deploy/systemd/dek-deployment-controller.service",
                     "deploy/systemd/dek-deployment-controller.timer", "deploy/systemd/dek-generation-boot.service",
                     "deploy/review_gate.py", "deploy/gate_entrypoint.py", "deploy/git_wrapper.py"):
            self.assertFalse(Path(path).exists(), path)

    def test_all_stage_b_services_are_non_root_capability_empty_and_controller_free(self):
        # *-manual.service units are a deliberately different, narrow category:
        # tiny root-owned bridges that only exist to turn an unprivileged
        # reviewer-written marker file into `systemctl start` of one fixed,
        # named unit (see dek-source-ingest-manual.service, already live, and
        # dek-review-publish-manual.service) -- never a general admin surface.
        manual_bridges = set(Path("deploy/systemd").glob("dek-*-manual.service"))
        for path in Path("deploy/systemd").glob("dek-*.service"):
            if path in manual_bridges: continue
            text = path.read_text(encoding="utf-8")
            if "@" in path.name: continue
            self.assertRegex(text, r"(?m)^User=dek-[a-z-]+$")
            self.assertIn("CapabilityBoundingSet=", text)
            self.assertIn("AmbientCapabilities=", text)
            for forbidden in ("User=root", "sudo", "systemctl", "org.freedesktop.systemd", "/run/systemd/private"):
                self.assertNotIn(forbidden, text)
        for path in manual_bridges:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("User=root", text)
            self.assertIn("NoNewPrivileges=true", text)
            self.assertRegex(text, r"ExecStart=/usr/bin/systemctl start (?:--wait )?dek-[a-z0-9@.-]+\n")
        for name in ("dek-review-publish.service","dek-builder.service","dek-activator.service"):
            unit=Path("deploy/systemd",name).read_text()
            self.assertNotIn("ConditionPathExists",unit)
            self.assertIn("ExecCondition=+",unit)
            self.assertIn("--validate-marker --marker /var/lib/dek-readiness/automation-ready",unit)
        ingest=Path("deploy/systemd/dek-source-ingest.service").read_text()
        self.assertNotIn("ConditionPathExists",ingest)
        self.assertIn("ExecCondition=+",ingest)
        self.assertIn("readiness.py --config /etc/dek-readiness.json",ingest)
        self.assertNotIn("--validate-marker",ingest)
        refresh=Path("deploy/systemd/dek-source-refresh.service").read_text()
        self.assertNotIn("ExecCondition=",refresh)
        self.assertIn("IPAddressDeny=any",refresh)

    def test_manual_runbook_has_exact_install_backup_and_rollback_inventory(self):
        text = Path("deploy/PRODUCTION_ROLLOUT.md").read_text(encoding="utf-8")
        self.assertIn("independently verified package", text)
        self.assertIn("Checkpoint A0", text)
        self.assertIn("install -o root -g root -m 0644", text)
        self.assertIn("backup-inventory.txt", text)
        self.assertIn("rollback-inventory.txt", text)
        self.assertNotIn("stage_a.py", text)

    def test_setgid_dac_matrix_and_fixed_git_credential_are_declared(self):
        matrix = Path("deploy/DAC_MATRIX.tsv").read_text(encoding="utf-8")
        for flow in ("decision-to-publisher", "build-to-activator", "activator-to-web-qa", "outcome-to-publisher"):
            self.assertIn(flow, matrix)
        publisher = Path("deploy/systemd/dek-review-publish.service").read_text(encoding="utf-8")
        self.assertIn("LoadCredential=git-credentials:", publisher)
        self.assertIn("DEK_FIXED_ORIGIN=https://github.com/chenponsh/dek.git", publisher)
        self.assertNotIn("dek-repository", publisher)
        self.assertNotIn("dek-repository", Path("deploy/systemd/dek-source-ingest.service").read_text())

    def test_review_readiness_fails_closed_on_ids_tls_and_callback(self):
        valid={"review_origin":"https://review.example", "oauth_callback":"https://review.example/auth/callback",
               "reviewer_ids":["enterprise-123"], "expected_addresses":["192.0.2.10"],
               "readiness_url":"https://review.example/__ready"}
        self.assertEqual(validate_configuration(valid),("review.example",443))
        for change in ({"reviewer_ids":[]},{"review_origin":"http://review.example"},{"oauth_callback":"https://other.example/auth/callback"}):
            with self.assertRaises(ReadinessError): validate_configuration({**valid,**change})

    def test_systemd_credential_validation_uses_open_inode_and_exact_mode(self):
        code=Path("deploy/release_bundle.py").read_text(encoding="utf-8")
        self.assertIn("os.fstat",code)
        self.assertIn("O_NOFOLLOW",code)
        self.assertIn("0o400",code)

    @unittest.skipUnless(os.geteuid()==0 and shutil.which("setpriv"),"requires root and setpriv")
    def test_real_numeric_uid_gid_dac_positive_negative_and_secret_probes(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root=Path(temporary); os.chmod(root,0o755)
            producer,consumer,unrelated,shared=62001,62002,62003,62020
            for flow in ("decision","build","release","outcome"):
                directory=root/flow; directory.mkdir(); os.chown(directory,producer,shared); os.chmod(directory,0o2750)
                artifact=directory/"artifact"; artifact.write_text(flow); os.chown(artifact,producer,shared); os.chmod(artifact,0o640)
                allowed=subprocess.run(["setpriv",f"--reuid={consumer}",f"--regid={consumer}",f"--groups={shared}","test","-r",str(artifact)])
                denied=subprocess.run(["setpriv",f"--reuid={unrelated}",f"--regid={unrelated}","--clear-groups","test","-r",str(artifact)])
                denied_write=subprocess.run(["setpriv",f"--reuid={consumer}",f"--regid={consumer}",f"--groups={shared}","test","-w",str(artifact)])
                self.assertEqual(allowed.returncode,0,flow); self.assertNotEqual(denied.returncode,0,flow); self.assertNotEqual(denied_write.returncode,0,flow)
            secrets=root/"secrets"; secrets.mkdir(); os.chown(secrets,producer,producer); os.chmod(secrets,0o700)
            credential=secrets/"credential"; credential.write_text("not-a-real-secret"); os.chown(credential,producer,producer); os.chmod(credential,0o400)
            command=["setpriv",f"--reuid={producer}",f"--regid={producer}","--clear-groups","/usr/bin/python3","-c",
                     "from pathlib import Path; from deploy.release_bundle import validate_systemd_credential; validate_systemd_credential(Path("+repr(str(credential))+"))"]
            self.assertEqual(subprocess.run(command,cwd=Path.cwd()).returncode,0)
            self.assertNotEqual(subprocess.run(["setpriv",f"--reuid={consumer}",f"--regid={consumer}","--clear-groups","test","-r",str(credential)]).returncode,0)


class Round3SliceTests(unittest.TestCase):
    def test_auth_env_returns_real_basic_header_and_source_has_no_placeholder(self):
        from deploy.release_bundle import _auth_env
        with tempfile.TemporaryDirectory() as temporary:
            credential = Path(temporary) / "git-credentials"
            credential.write_text("https://alice:s3cret@github.com/chenponsh/dek.git", encoding="utf-8")
            env = _auth_env("https://github.com/chenponsh/dek.git", credential)
            self.assertEqual(env["GIT_CONFIG_KEY_1"], "http.https://github.com/chenponsh/dek.git.extraHeader")
            expected = "Basic " + base64.b64encode(b"alice:s3cret").decode()
            self.assertEqual(env["GIT_CONFIG_VALUE_1"], "Authorization: " + expected)
        for rel in ("deploy/release_bundle.py", "deploy/source_ingest_entrypoint.py"):
            self.assertNotIn("***", Path(rel).read_text(encoding="utf-8"), rel)

    def test_builder_and_publisher_agree_on_generation_directory_end_to_end(self):
        key = Ed25519PrivateKey.generate()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"; repo.mkdir()
            (repo / "web" / "assets").mkdir(parents=True)
            shutil.copy2("web/site.py", repo / "web" / "site.py")
            for f in ("style.css", "app.js", "search.js", "page.js"):
                shutil.copy2(f"web/assets/{f}", repo / f"web/assets/{f}")
            (repo / "qa" / "dek_qa").mkdir(parents=True)
            for f in ("__init__.py", "index.py", "build_index.py"):
                shutil.copy2(f"qa/dek_qa/{f}", repo / f"qa/dek_qa/{f}")
            (repo / "ingestion" / "automation").mkdir(parents=True)
            for f in ("__init__.py", "audit.py", "audit_exclusions.json"):
                shutil.copy2(f"ingestion/automation/{f}", repo / f"ingestion/automation/{f}")
            for d in ("ingestion/automation/tests", "web/tests", "qa/tests"):
                (repo / d).mkdir(parents=True)
                (repo / d / "test_trivial.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n", encoding="utf-8")
            (repo / "wiki").mkdir()
            (repo / "wiki" / "a.md").write_text("---\nquestion: q\n---\n\nbody\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@i", "commit", "-qm", "one"], cwd=repo, check=True)
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()
            bundle = root / "repository.bundle"
            subprocess.run(["git", "bundle", "create", str(bundle), "HEAD"], cwd=repo, check=True)
            bundle_sha = hashlib.sha256(bundle.read_bytes()).hexdigest()
            decision_id = "decision-12345678"; nonce = decision_id
            approval = {"schema_version": 2, "decision_id": decision_id, "nonce": nonce,
                        "origin": "https://github.com/chenponsh/dek.git", "commit": commit, "tree": tree, "bundle_sha256": bundle_sha}
            canonical = b"dek-approved-bundle-v2\0" + json.dumps(approval, sort_keys=True, separators=(",", ":")).encode()
            approved = root / "approved"; builds = root / "builds"; approved.mkdir(); builds.mkdir()
            pkg = approved / decision_id; pkg.mkdir()
            (pkg / "approval.json").write_text(json.dumps(approval), encoding="utf-8")
            (pkg / "approval.sig").write_bytes(key.sign(canonical))
            shutil.copy2(bundle, pkg / "repository.bundle")
            pub = root / "pub.pem"
            pub.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
            cfg = root / "builder.json"
            cfg.write_text(json.dumps({"approved_root": str(approved), "build_root": str(builds), "approval_public_key": str(pub)}), encoding="utf-8")
            self.assertEqual(builder_main(["--config", str(cfg)]), 0)
            generation = f"{decision_id}-{nonce}"
            self.assertTrue((builds / generation / "release.json").is_file(), "builder must emit the generation-named directory")
            self.assertFalse((builds / decision_id).exists(), "builder must not emit a raw decision-id directory")
            archive = root / "archive"; archive.mkdir()
            shutil.copy2(bundle, archive / (bundle_sha + ".bundle"))
            decision = {"decision_id": decision_id, "snapshot_commit": commit, "snapshot_tree": tree, "snapshot_bundle_sha256": bundle_sha}
            publisher = ReleasePublisher("https://github.com/chenponsh/dek.git", key, root / "missing-credential")
            try:
                process_decision(publisher, decision, approved, builds, archive)
            except (BundleError, FileNotFoundError, OSError):
                pass
            self.assertFalse((builds / generation / "release.sig").exists(), "current releases use only the signed activation gate")
            self.assertEqual(json.loads((builds / generation / "release.json").read_text())["generation"], generation)

    def test_activator_is_read_only_on_builds_dac_declaration(self):
        sysusers = Path("deploy/sysusers/dek-review-deploy.conf").read_text(encoding="utf-8")
        self.assertNotRegex(sysusers, re.compile(r"^m\s+dek-activator\s+dek-build-(share|write)\s*$", re.M))
        self.assertRegex(sysusers, re.compile(r"^m\s+dek-publisher\s+dek-build-write\s*$", re.M))
        tmpfiles = Path("deploy/tmpfiles/dek-review-deploy.conf").read_text(encoding="utf-8")
        m = re.search(r"^d\s+/var/spool/dek-activate/builds\s+(\d+)\s+(\S+)\s+(\S+)\s", tmpfiles, re.M)
        self.assertIsNotNone(m, "builds dir must be declared in tmpfiles")
        mode, owner, group = int(m.group(1), 8), m.group(2), m.group(3)
        self.assertEqual(owner, "dek-builder")
        self.assertEqual(group, "dek-build-write")
        self.assertEqual(mode & 0o002, 0, "no world write on builds")
        self.assertEqual(mode & 0o020, 0o020, "group write for publisher")
        matrix = Path("deploy/DAC_MATRIX.tsv").read_text(encoding="utf-8")
        self.assertRegex(matrix, r"publisher-to-builder\tdek-publisher\tdek-builder\t/var/spool/dek-build/approved\t")
        self.assertNotIn("dek-build-share", matrix)

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("setpriv"), "requires root and setpriv")
    def test_real_probe_activator_cannot_write_builds_but_publisher_can(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root = Path(temporary); os.chmod(root, 0o755)
            builds = root / "builds"; builds.mkdir()
            builder_uid, publisher_uid, activator_uid, write_gid = 63101, 63102, 63103, 63110
            os.chown(builds, builder_uid, write_gid); os.chmod(builds, 0o2775)
            pub_write = subprocess.run(["setpriv", f"--reuid={publisher_uid}", f"--regid={publisher_uid}", f"--groups={write_gid}", "test", "-w", str(builds)])
            self.assertEqual(pub_write.returncode, 0, "publisher must write builds")
            act_write = subprocess.run(["setpriv", f"--reuid={activator_uid}", f"--regid={activator_uid}", "--clear-groups", "test", "-w", str(builds)])
            self.assertNotEqual(act_write.returncode, 0, "activator must not write builds")
            act_read = subprocess.run(["setpriv", f"--reuid={activator_uid}", f"--regid={activator_uid}", "--clear-groups", "test", "-r", str(builds)])
            self.assertEqual(act_read.returncode, 0, "activator must read builds")

    def test_package_sha256_covers_complete_install_manifest(self):
        manifest = {}
        for line in Path("deploy/PACKAGE.sha256").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line: continue
            digest, rel = line.split(None, 1)
            manifest[rel] = digest
        expected = []
        for top in ("deploy", "web", "qa", "ingestion/automation"):
            for path in sorted(Path(top).rglob("*")):
                if path.is_dir(): continue
                rel = path.as_posix()
                if rel == "deploy/PACKAGE.sha256": continue
                if "__pycache__" in path.parts or path.suffix == ".pyc": continue
                expected.append(rel)
        self.assertEqual(sorted(set(expected) - set(manifest)), [], "PACKAGE.sha256 is missing install-manifest files")
        for rel, digest in manifest.items():
            self.assertEqual(hashlib.sha256(Path(rel).read_bytes()).hexdigest(), digest, rel)

    def test_fixed_command_sandbox_path_can_locate_node_and_uv(self):
        # BundleBuilder.FIXED_COMMANDS runs `web/tests` (needs `node`, for
        # test_search.py's real JS execution) and `qa/tests` (needs `uv`, for
        # test_dependency_lock.py) as a release gate via _run()'s safe_env.
        # PATH="/usr/bin:/bin" doesn't cover either -- every build silently
        # failed those steps regardless of what was actually being released.
        from deploy.release_bundle import _run
        output = _run(("/bin/sh", "-c", "command -v node && command -v uv")).decode()
        self.assertIn("node", output)
        self.assertIn("uv", output)

    def test_runbook_documents_seed_lock_non_ff_and_builder_sandbox(self):
        text = Path("deploy/PRODUCTION_ROLLOUT.md").read_text(encoding="utf-8")
        self.assertIn("release.lock", text)
        self.assertRegex(text.lower(), r"non-fast-forward|not a fast-forward|fast-forward.*reject")
        self.assertRegex(text.lower(), r"threat model|sandbox.*(build|test)|runs?.*(build|test).*code|executes.*(build|test)")


if __name__ == "__main__": unittest.main()


class Round4SliceTests(unittest.TestCase):
    def test_qa_proof_parent_is_traversable_but_not_writable_and_real_dac_works(self):
        tmpfiles=Path("deploy/tmpfiles/dek-review-deploy.conf").read_text()
        self.assertRegex(tmpfiles,r"(?m)^d /run/dek-proofs 0751 dek-activator dek-proof-read -$")
        self.assertRegex(tmpfiles,r"(?m)^d /run/dek-proofs/qa 2750 dek-qa dek-proof-read -$")
        if os.geteuid()!=0 or not shutil.which("setpriv"): return
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root=Path(temporary); os.chmod(root,0o755); parent=root/"proofs"; qa=parent/"qa"
            qa_uid,act_uid,bad_uid,proof_gid=64101,64102,64103,64110
            parent.mkdir(); os.chown(parent,act_uid,proof_gid); os.chmod(parent,0o751)
            qa.mkdir(); os.chown(qa,qa_uid,proof_gid); os.chmod(qa,0o2750)
            run=lambda uid,groups,*cmd: subprocess.run(["setpriv",f"--reuid={uid}",f"--regid={uid}",f"--groups={groups}" if groups else "--clear-groups",*cmd])
            self.assertEqual(run(qa_uid,proof_gid,"test","-x",str(parent)).returncode,0)
            self.assertEqual(run(qa_uid,proof_gid,"touch",str(qa/"active.json")).returncode,0)
            os.chmod(qa/"active.json",0o640)
            self.assertEqual(run(act_uid,proof_gid,"test","-r",str(qa/"active.json")).returncode,0)
            self.assertNotEqual(run(qa_uid,proof_gid,"touch",str(parent/"escape")).returncode,0)
            self.assertNotEqual(run(bad_uid,None,"test","-r",str(qa/"active.json")).returncode,0)

    def test_reconcile_spent_commit_finishes_without_reproving_and_detects_inconsistency(self):
        with tempfile.TemporaryDirectory() as temporary:
            cfg=ActivatorConfig.under(Path(temporary)); cfg.prepare(); seed=Activator(cfg,proof_reader=lambda k,e:dict(e))
            release=seed.test_release("g1",sequence=1); expected=seed._validate_release(release)
            atomic_json(cfg.active,expected); journal=cfg.journal/"j.json"
            atomic_json(journal,{"status":"prepared","requested":expected,"previous":None,"recorded_at":1})
            atomic_json(cfg.spent/(expected["nonce"]+".json"),{"sequence":1,"generation":"g1"})
            atomic_json(cfg.outcomes/(expected["nonce"]+".json"),{"status":"succeeded",**expected,"proved_at":1})
            Activator(cfg,proof_reader=lambda *_: (_ for _ in ()).throw(ActivationError("transient"))).reconcile()
            self.assertEqual(json.loads(journal.read_text())["status"],"succeeded")
            atomic_json(journal,{"status":"prepared","requested":expected,"previous":None,"recorded_at":1})
            atomic_json(cfg.spent/(expected["nonce"]+".json"),{"sequence":9,"generation":"wrong"})
            with self.assertRaisesRegex(ActivationError,"committed activation state inconsistent"):
                seed.reconcile()

    def test_publisher_loop_records_one_failure_and_continues_then_retries(self):
        decisions=[{"decision_id":"stale"},{"decision_id":"fresh"}]; calls=[]; states={}
        def worker(decision):
            calls.append(decision["decision_id"])
            if decision["decision_id"]=="stale": raise BundleError("non-fast-forward")
            return "pushed"
        process_records(decisions,worker,lambda key,value:states.__setitem__(key,value))
        self.assertEqual(calls,["stale","fresh"]); self.assertEqual(states["stale"]["status"],"failed")
        self.assertEqual(states["fresh"]["status"],"published")
        calls.clear(); process_records(decisions,worker,lambda key,value:states.__setitem__(key,value))
        self.assertEqual(calls,["stale","fresh"])

    def test_credential_validation_is_inode_safe_readable_and_owner_agnostic(self):
        from deploy.release_bundle import validate_systemd_credential
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/"credential"; path.write_text("x"); os.chmod(path,0o400)
            validate_systemd_credential(path)
            link=path.with_name("link"); link.symlink_to(path)
            with self.assertRaises(BundleError): validate_systemd_credential(link)
            hard=path.with_name("hard"); os.link(path,hard)
            with self.assertRaises(BundleError): validate_systemd_credential(path)
        code=Path("deploy/release_bundle.py").read_text()
        self.assertNotIn("st_uid!=os.geteuid()",code)

    def test_credential_validation_accepts_real_systemd_load_credential_mode(self):
        """Real systemd LoadCredential= delivery on this host is root:root
        0440, not the 0400 this check originally required -- reproduced with
        `systemd-run -p LoadCredential=... -p User=dek-source-ingest`, which
        crash-looped dek-source-ingest-proof.service with "unsafe systemd
        credential" the first time this pipeline actually ran for real."""
        from deploy.release_bundle import validate_systemd_credential
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/"credential"; path.write_text("x"); os.chmod(path,0o440)
            validate_systemd_credential(path)
            too_loose=Path(temporary)/"too-loose"; too_loose.write_text("x"); os.chmod(too_loose,0o444)
            with self.assertRaises(BundleError): validate_systemd_credential(too_loose)

    def test_git_environment_explicitly_disables_external_attributes_and_filters(self):
        code=Path("deploy/release_bundle.py").read_text()+Path("deploy/source_ingest_entrypoint.py").read_text()+Path("web/review.py").read_text()
        self.assertIn('"GIT_ATTR_NOSYSTEM":"1"',code)
        self.assertIn('"GIT_CONFIG_SYSTEM":"/dev/null"',code)
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); repo=root/"repo"; repo.mkdir(); marker=root/"executed"
            subprocess.run(["git","init","-q"],cwd=repo,check=True)
            (repo/".gitattributes").write_text("*.txt filter=evil\n"); (repo/"a.txt").write_text("safe")
            subprocess.run(["git","add","."],cwd=repo,check=True); subprocess.run(["git","-c","user.name=t","-c","user.email=t@i","commit","-qm","x"],cwd=repo,check=True)
            global_cfg=root/"global"; global_cfg.write_text(f"[filter \"evil\"]\n clean = sh -c 'touch {marker}; cat'\n smudge = sh -c 'touch {marker}; cat'\n")
            module=__import__('deploy.release_bundle',fromlist=['GIT','_run'])
            module._run((*module.GIT,"-c","protocol.file.allow=always","clone","--",str(repo),str(root/"clone")),env={"GIT_CONFIG_GLOBAL":str(global_cfg)})
            self.assertFalse(marker.exists())

    def test_render_nonce_pins_snapshot_across_submit(self):
        class Source:
            def __init__(self,roots): self.roots=iter(roots)
            def current(self): return next(self.roots)
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); one=root/"one"; two=root/"two"
            for directory,text in ((one,"one"),(two,"two")):
                (directory/"ingestion/rough").mkdir(parents=True); (directory/"ingestion/rough/a.md").write_text(f"---\nstatus: pending_review\nsource_item_key: sha256:{'1'*64}\n---\n{text}\n")
                subprocess.run(["git","init","-q"],cwd=directory,check=True); subprocess.run(["git","add","."],cwd=directory,check=True); subprocess.run(["git","-c","user.name=t","-c","user.email=t@i","commit","-qm","x"],cwd=directory,check=True)
            nonces=MemoryFormNonceStore(clock=lambda:1); service=__import__('web.review',fromlist=['ReviewService']).ReviewService(Source([one,two]),root/"q",audit_key=b"a"*16,queue_key=b"b"*16,nonces=nonces,clock=lambda:1)
            rendered=service.render("s").decode(); nonce=re.search('name="form_nonce" value="([^"]+)',rendered).group(1)
            binding=__import__('web.review',fromlist=['rough_binding_at']).rough_binding_at(one,PurePosixPath("ingestion/rough/a.md"))
            from urllib.parse import urlencode
            body=urlencode({"form_nonce":nonce,"rough_path":binding.path,"rough_sha256":binding.sha256,"rough_version":binding.version,"action":"reject","wiki_path":"","candidate_markdown":"","comment":"no"}).encode()
            service.submit_form(body,session_id="s",user_id="u")
            self.assertEqual(json.loads((root/"q").read_text())["snapshot_commit"],subprocess.check_output(["git","rev-parse","HEAD"],cwd=one,text=True).strip())

    def test_runbook_inventory_covers_git_auth_secrets_and_absent_cleanup(self):
        text=Path("deploy/PRODUCTION_ROLLOUT.md").read_text()
        for path in ("/var/lib/dek-git-auth","/var/lib/dek-publisher/secrets/approval-signing-key.pem","/var/lib/dek-publisher/secrets/review-decision-key","/var/lib/dek-review/secrets/review-decision-key","/var/lib/dek-web/secrets/generation-proof-secret","/var/lib/dek-activator/secrets/web-generation-proof"):
            self.assertIn(path,text)
        self.assertIn("deploy/rollback.py",text)
        self.assertIn("a6_cutover.py recover",text)
        self.assertIn("tree-manifest.json", text)
        self.assertIn("removes every inventory root", text)

class Round5SliceTests(unittest.TestCase):
    def test_append_supports_long_locked_records_and_reader_skips_corrupt_records(self):
        import unittest.mock as mock
        from web.review import append_record, iter_valid_decisions, decision_mac
        with tempfile.TemporaryDirectory() as temporary:
            q=Path(temporary)/"q.jsonl"; key=b"k"*32
            good={"record_type":"decision","decision_id":"good","action":"approve"}; good["decision_mac"]=decision_mac(good,key)
            append_record(q,good)
            long_record={"record_type":"decision","decision_id":"long","action":"approve","candidate_markdown":"x"*100_000}
            long_record["decision_mac"]=decision_mac(long_record,key)
            append_record(q,long_record)
            q.write_bytes(q.read_bytes()+b'{"truncated"\n'+b'{"record_type":"decision","decision_id":"bad","action":"approve","decision_mac":"hmac-sha256:00"}\n'+json.dumps(good).encode()+b"\n")
            self.assertEqual([x["decision_id"] for x in iter_valid_decisions(q,key)],["good","long","good"])

    def test_append_retries_short_writes_until_the_record_is_complete(self):
        import unittest.mock as mock
        from web.review import append_record
        with tempfile.TemporaryDirectory() as temporary:
            q=Path(temporary)/"q.jsonl"
            real_write=os.write
            def short_write(fd,payload):
                return real_write(fd,payload[:max(1,len(payload)//2)])
            with mock.patch("web.review.os.write",side_effect=short_write):
                append_record(q,{"record_type":"decision","candidate_markdown":"x"*10_000})
            parsed=json.loads(q.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed["candidate_markdown"]),10_000)

    def test_append_separates_a_crash_truncated_tail_from_the_next_record(self):
        from web.review import append_record, decision_mac, iter_valid_decisions
        with tempfile.TemporaryDirectory() as temporary:
            q=Path(temporary)/"q.jsonl"; key=b"k"*32
            q.write_bytes(b'{"record_type":"decision","candidate_markdown":"partial')
            good={"record_type":"decision","decision_id":"good","action":"approve"}
            good["decision_mac"]=decision_mac(good,key)
            append_record(q,good)
            self.assertEqual([item["decision_id"] for item in iter_valid_decisions(q,key)],["good"])

    def test_process_records_isolates_system_exit_but_not_keyboard_interrupt(self):
        calls=[]; states={}
        def worker(d):
            calls.append(d["decision_id"])
            if d["decision_id"]=="bad": raise SystemExit("missing archive")
            return "pushed"
        process_records([{"decision_id":"bad"},{"decision_id":"good"}],worker,lambda k,v:states.__setitem__(k,v))
        self.assertEqual(calls,["bad","good"]); self.assertEqual(states["bad"]["error_type"],"SystemExit")
        with self.assertRaises(KeyboardInterrupt): process_records([{"decision_id":"x"}],lambda _: (_ for _ in ()).throw(KeyboardInterrupt()),lambda *_:None)

    def test_process_packages_prints_the_real_traceback_on_a_retryable_failure(self):
        """Same masking problem as process_records: builder_entrypoint.py's
        quarantine record was {"error_type": "BundleError"/"PermissionError",
        ...} with no message or traceback, and dek-builder.service itself
        exits 0 either way -- every real cause (a failing test, a permission
        bug) looked identical from the journal."""
        from deploy.builder_entrypoint import process_packages
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            approved = root / "approved"; approved.mkdir()
            builds = root / "builds"; builds.mkdir()
            failures = root / "failures"; failures.mkdir()
            package = approved / "pkg"; package.mkdir()
            (package / "approval.json").write_text(json.dumps({"decision_id": "d" * 20, "nonce": "n" * 20}))

            class FailingBuilder:
                def build(self, package, output):
                    raise PermissionError("[Errno 13] Permission denied: '/var/spool/dek-build/approved/.builder-failures'")

            stderr = io.StringIO()
            with redirect_stderr(stderr):
                process_packages(FailingBuilder(), approved, builds, failures)
            self.assertIn("PermissionError", stderr.getvalue())
            self.assertIn(".builder-failures", stderr.getvalue())

    def test_process_records_prints_the_real_traceback_on_a_retryable_failure(self):
        """error_type alone (e.g. "PermissionError", with no message or
        traceback) gave no way to diagnose a real production failure from
        the journal -- every decision looked like a generic retryable
        failure while dek-review-publish.service itself exited 0, masking
        the actual cause behind an apparently-successful oneshot unit."""
        def worker(d): raise PermissionError("[Errno 13] Permission denied: '/var/lib/dek-activate/outcomes'")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            process_records([{"decision_id":"bad"}], worker, lambda k, v: None)
        self.assertIn("PermissionError", stderr.getvalue())
        self.assertIn("/var/lib/dek-activate/outcomes", stderr.getvalue())

    def test_spent_without_outcome_is_reconstructed_and_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            cfg=ActivatorConfig.under(Path(temporary)); cfg.prepare(); a=Activator(cfg,proof_reader=lambda *_: (_ for _ in ()).throw(AssertionError("must not reprove")),clock=lambda:7)
            release=a.test_release("g1",sequence=1); expected=a._validate_release(release)
            atomic_json(cfg.active,expected); journal=cfg.journal/"j.json"; atomic_json(journal,{"status":"prepared","requested":expected,"previous":None,"recorded_at":1})
            atomic_json(cfg.spent/(expected["nonce"]+".json"),{"sequence":1,"generation":"g1"})
            a.reconcile(); self.assertEqual(json.loads((cfg.outcomes/(expected["nonce"]+".json")).read_text())["proved_at"],7)
            self.assertEqual(json.loads(journal.read_text())["status"],"succeeded")
            (cfg.outcomes/(expected["nonce"]+".json")).unlink(); atomic_json(journal,{"status":"prepared","requested":{**expected,"tree":"9"*40},"previous":None,"recorded_at":1})
            with self.assertRaises(ActivationError): a.reconcile()

    def test_builder_output_is_traversable_readonly_by_real_activator_identity(self):
        code=Path("deploy/builder_entrypoint.py").read_text()
        self.assertIn("make_activator_readable",code)
        if os.geteuid()==0 and shutil.which("setpriv"):
            with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
                root=Path(temporary); os.chmod(root,0o755); product=root/"actual"
                class B:
                    def build(self,p,t):
                        (t/"site").mkdir(parents=True); (t/"site/index.html").write_text("x"); (t/"release.json").write_text("{}")
                build_atomically(B(),root,product)
                uid=65103
                run=lambda *x: subprocess.run(["setpriv",f"--reuid={uid}",f"--regid={uid}","--clear-groups",*x]).returncode
                self.assertEqual(run("test","-r",str(product/"release.json")),0)
                self.assertEqual(run("test","-x",str(product/"site")),0)
                self.assertNotEqual(run("test","-w",str(product/"release.json")),0)

    def test_make_activator_readable_survives_the_real_restrict_suid_sgid_sandbox(self):
        # dek-builder.service sets RestrictSUIDSGID=true, which blocks any
        # chmod() call whose mode argument carries S_ISGID -- even a pure
        # no-op re-assertion of a bit the directory already has (confirmed
        # by direct systemd-run reproduction, not guessed). The setgid bit
        # this function used to (redundantly) re-assert is already correct
        # via inheritance from its setgid parent; this locks in that the
        # 0775-not-02775 fix actually runs clean under the real sandbox.
        if os.geteuid() != 0 or not shutil.which("systemd-run"):
            self.skipTest("requires root and systemd-run")
        with tempfile.TemporaryDirectory(dir="/opt") as parent:
            parent_path = Path(parent)
            os.chmod(parent_path, 0o2775)
            staged = parent_path / "staged"
            staged.mkdir()
            (staged / "file.txt").write_text("x")
            (staged / "sub").mkdir()
            script = (
                "import sys; sys.path.insert(0, '/srv/projects/dek'); "
                "from pathlib import Path; "
                "from deploy.builder_entrypoint import make_activator_readable; "
                f"make_activator_readable(Path({str(staged)!r}))"
            )
            result = subprocess.run([
                "systemd-run", "--pipe", "--collect", "--wait",
                "-p", "NoNewPrivileges=true", "-p", "RestrictSUIDSGID=true",
                "-p", f"ReadWritePaths={parent}",
                "/usr/bin/python3", "-c", script,
            ], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o775)
            self.assertEqual(stat.S_IMODE((staged/"sub").stat().st_mode), 0o775)
            self.assertEqual(stat.S_IMODE((staged/"file.txt").stat().st_mode), 0o664)

    def test_activator_entrypoint_scan_skips_dotfiles_and_incomplete_dirs(self):
        # BundleBuilder writes its own failure quarantine at builds/.builder-failures
        # (a real directory dek-activator's identity cannot read, by design). The
        # scan must skip dot-prefixed entries the same way builder_entrypoint.py's
        # own package scan already does -- without this, a single quarantined
        # failure sitting alongside real candidates crashes every activator run
        # with PermissionError, blocking activation entirely.
        from deploy.activator_entrypoint import _scan_candidate_dirs
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            hidden = root / ".builder-failures"; hidden.mkdir(mode=0o700)
            (hidden / "activation-ready.json").write_text("{}")
            (hidden / "activation-ready.sig").write_bytes(b"x")
            os.chmod(hidden, 0o000)
            incomplete = root / "incomplete-candidate"; incomplete.mkdir()
            (incomplete / "activation-ready.json").write_text("{}")
            real = root / "real-candidate"; real.mkdir()
            (real / "activation-ready.json").write_text("{}")
            (real / "activation-ready.sig").write_bytes(b"x")
            try:
                self.assertEqual(_scan_candidate_dirs(root), [real])
            finally:
                os.chmod(hidden, 0o700)

    def test_activator_entrypoint_orders_and_isolates_pending(self):
        from deploy.activator_entrypoint import activate_candidates
        calls=[]
        class A:
            def activate(self,p):
                calls.append(p.name)
                if p.name=="a": raise ActivationError("bad")
        activate_candidates(A(),[("d2","n", "b",Path("b")),("d1","n","a",Path("a"))])
        self.assertEqual(calls,["a","b"])

    def test_activator_entrypoint_fails_when_every_pending_candidate_fails(self):
        from deploy.activator_entrypoint import activate_candidates
        class A:
            def activate(self,p):
                raise ActivationError("bad signature")
        with self.assertRaisesRegex(ActivationError,"all pending activations failed"):
            activate_candidates(A(),[("d1","n","a",Path("a"))])

    def test_runbook_has_executable_seed_nginx_qa_and_rollback_gates(self):
        text=Path("deploy/PRODUCTION_ROLLOUT.md").read_text()
        for token in ("DEK_INITIAL_RELEASE","git bundle verify","release.sig","os.replace","nginx -t","https://regkb.chenponai.com/review/auth/callback","/etc/nginx/snippets/dek-review-location.conf","QA_HERMES_LOCK","python3.12","pip check","sha256sum -c /root/dek-backup-SHA256SUMS","tar --xattrs --acls --numeric-owner -xpf","unit-enablement.before","rollback.py"):
            self.assertIn(token,text)
        self.assertTrue(Path("deploy/nginx/dek-review.conf").is_file())
        self.assertTrue(Path("deploy/nginx/dek-review-location.conf").is_file())
        self.assertTrue(Path("deploy/rollback.py").is_file())


class Round9SliceTests(unittest.TestCase):
    """Publisher validation overwrites the builder-owned release.json without EPERM.

    Cross-component DAC contract: the builder's ``make_activator_readable()`` is the sole
    source of ``release.json``'s activator-readable 0664 mode.  Overwriting a file in place
    (``write_text`` truncates, it does not recreate the inode) never changes its mode, and
    the publisher is not ``release.json``'s owner (``dek-builder`` owns it), so the publisher
    MUST NOT ``chmod`` ``release.json`` -- that would raise EPERM without ``CAP_FOWNER``.
    """

    REPO_ROOT = str(Path(__file__).resolve().parents[2])

    @staticmethod
    def _build_package(root: Path, *, with_bundle: bool = False):
        from deploy.release_bundle import _canonical
        key = Ed25519PrivateKey.generate()
        package = root / "package"
        package.mkdir()
        bundle_sha = None
        if with_bundle:
            bundle = package / "repository.bundle"
            bundle.write_bytes(b"fake-bundle")
            bundle_sha = hashlib.sha256(bundle.read_bytes()).hexdigest()
        approval = {"schema_version": 2, "decision_id": "decision-12345678", "decision_sha256": "1" * 64,
                    "nonce": "decision-12345678", "origin": "https://github.com/chenponsh/dek.git",
                    "commit": "2" * 40, "tree": "3" * 40, "bundle_sha256": bundle_sha or ("4" * 64)}
        (package / "approval.json").write_text(json.dumps(approval, sort_keys=True, separators=(",", ":")) + "\n")
        (package / "approval.sig").write_bytes(key.sign(_canonical(approval)))
        (package / "site").mkdir()
        (package / "site/index.html").write_text("ok")
        (package / "dek-kb.json").write_text('{"version":4,"documents":[]}')
        artifacts = {"dek-kb.json": hashlib.sha256((package / "dek-kb.json").read_bytes()).hexdigest(),
                     "site/index.html": hashlib.sha256((package / "site/index.html").read_bytes()).hexdigest()}
        claim = {**approval, "generation": "decision-12345678-decision-12345678", "artifacts": artifacts}
        (package / "release.json").write_text(json.dumps(claim, sort_keys=True, separators=(",", ":")) + "\n")
        key_pem = root / "signing-key.pem"
        key_pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
        return key, package, approval, artifacts, key_pem

    def _finalize_as(self, package: Path, key_pem: Path, uid: int, write_gid: int, *, in_group: bool):
        """Run ``ReleasePublisher.finalize`` as a real non-root identity via ``setpriv``."""
        runner = package.parent / "finalize_runner.py"
        runner.write_text(
            "import sys, json\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {self.REPO_ROOT!r})\n"
            "from deploy.release_bundle import ReleasePublisher\n"
            "from cryptography.hazmat.primitives.serialization import load_pem_private_key\n"
            "pkg = Path(sys.argv[1])\n"
            "key = load_pem_private_key(Path(sys.argv[2]).read_bytes(), password=None)\n"
            "publisher = object.__new__(ReleasePublisher)\n"
            "publisher.signing_key = key\n"
            "final = publisher.finalize(pkg)\n"
            "print(json.dumps({'generation': final['generation'], 'artifacts': final['artifacts']}, sort_keys=True))\n",
            encoding="utf-8",
        )
        os.chmod(runner, 0o644)
        groups = [f"--groups={write_gid}"] if in_group else ["--clear-groups"]
        command = ["setpriv", f"--reuid={uid}", f"--regid={uid}", *groups,
                   "/usr/bin/python3", str(runner), str(package), str(key_pem)]
        return subprocess.run(command, cwd=self.REPO_ROOT, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)

    def test_finalize_does_not_chmod_builder_owned_release(self):
        code = Path("deploy/release_bundle.py").read_text(encoding="utf-8")
        self.assertNotIn("os.chmod(release_json", code)
        self.assertNotIn("release_sig.write_bytes", code)

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("setpriv"), "requires root and setpriv")
    def test_finalize_as_publisher_overwrites_builder_release_json_without_eperm_and_preserves_mode(self):
        import stat
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root = Path(temporary)
            os.chmod(root, 0o755)  # temp root is 0700; make it traversable for the real identity
            key, package, approval, artifacts, key_pem = self._build_package(root)
            builder_uid, publisher_uid, write_gid = 69201, 69202, 69210
            # Realistic build-to-activator ownership: dek-builder:dek-build-write, setgid 2775.
            # release.json arrives 0664 from the builder's make_activator_readable().
            for path in [package, *package.rglob("*")]:
                os.chown(path, builder_uid, write_gid)
                os.chmod(path, 0o2775 if path.is_dir() else 0o664)
            self.assertEqual(stat.S_IMODE((package / "release.json").stat().st_mode), 0o664,
                             "builder must preset release.json to 0664")
            untouched = {}
            for name in ("approval.json", "approval.sig", "dek-kb.json", "site/index.html"):
                p = package / name
                untouched[name] = (hashlib.sha256(p.read_bytes()).hexdigest(), stat.S_IMODE(p.stat().st_mode))

            # The publisher is NOT release.json's owner and has no CAP_FOWNER: the removed
            # chmod(release.json) is exactly what used to raise EPERM here.
            proc = self._finalize_as(package, key_pem, publisher_uid, write_gid, in_group=True)
            self.assertEqual(proc.returncode, 0, f"finalize must not EPERM: {proc.stderr}")

            # release.json: overwritten in place by the publisher, mode unchanged (builder preset 0664).
            self.assertEqual(stat.S_IMODE((package / "release.json").stat().st_mode), 0o664,
                             "release.json must keep builder-preset 0664 across the overwrite")
            final = json.loads((package / "release.json").read_text(encoding="utf-8"))
            self.assertEqual(final["generation"], "decision-12345678-decision-12345678")
            self.assertEqual(final["artifacts"], artifacts)

            self.assertFalse((package / "release.sig").exists())

            # approval.* and the static artifacts are untouched by finalize.
            for name, (digest, mode) in untouched.items():
                p = package / name
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), digest, f"{name} content untouched")
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), mode, f"{name} mode untouched")

    def test_publish_does_not_reset_finalized_release_permissions(self):
        import stat
        import unittest.mock as mock
        import deploy.release_bundle as rb
        with tempfile.TemporaryDirectory() as temporary:
            key, package, approval, artifacts, _ = self._build_package(Path(temporary), with_bundle=True)
            publisher = object.__new__(ReleasePublisher)
            publisher.signing_key = key
            credential = Path(temporary) / "git-credentials"
            credential.write_text("https://alice:s3cret@github.com/chenponsh/dek.git")
            publisher.origin = "https://github.com/chenponsh/dek.git"
            publisher.credential_file = credential
            old = os.umask(0o007)
            try:
                publisher.finalize(package)
            finally:
                os.umask(old)
            mode = stat.S_IMODE((package / "release.json").stat().st_mode)
            commit, tree = approval["commit"], approval["tree"]

            def fake_run(arguments, *, cwd=None, env=None, timeout=120):
                args = list(arguments)
                if "push" in args:
                    return b""
                if "clone" in args:
                    return b""
                if "rev-parse" in args:
                    last = args[-1]
                    if last.endswith("^{tree}"):
                        return tree.encode()
                    if last.endswith("^{commit}"):
                        return commit.encode()
                raise AssertionError(f"unexpected git command: {arguments}")

            with mock.patch.object(rb, "_run", side_effect=fake_run):
                publisher.publish(package)
            self.assertEqual(stat.S_IMODE((package / "release.json").stat().st_mode), mode)
            self.assertFalse((package / "release.sig").exists())


class PrepareChangeRoughPromotionTests(unittest.TestCase):
    """ingestion/automation/audit.py's lifecycle check requires every rough
    marked status: promoted to also carry a wiki_target -- but prepare_change
    only ever flipped the status line, never wiki_target, so every rough
    published for the first time (wiki_target still blank from ingestion)
    permanently failed the builder's own audit step on the very next commit,
    with no way to recover since the rough was already committed promoted."""

    def test_prepare_change_fills_in_the_approved_wiki_target_on_the_rough(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); repo = root / "repo"
            (repo / "ingestion/rough").mkdir(parents=True)
            (repo / "wiki").mkdir()
            rough_text = "---\nstatus: pending_review\nwiki_target:\n---\n\nbody\n"
            (repo / "ingestion/rough/a.md").write_text(rough_text, encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@i", "commit", "-qm", "x"], cwd=repo, check=True)
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()
            rough_sha256 = "sha256:" + hashlib.sha256(rough_text.encode("utf-8")).hexdigest()

            key = Ed25519PrivateKey.generate()
            publisher = ReleasePublisher(str(repo), key, root / "missing-credential", test_only_local_origin=True)
            decision = {"decision_id": "d" * 20, "action": "approve",
                        "snapshot_commit": commit, "snapshot_tree": tree,
                        "rough_path": "ingestion/rough/a.md", "rough_sha256": rough_sha256,
                        "wiki_path": "wiki/x.md", "candidate_markdown": "# x\n"}
            output = root / "prepared"
            publisher.prepare_change(output, decision)

            check = root / "check"
            subprocess.run(["git", "clone", "--quiet", "--no-checkout", str(output / "repository.bundle"), str(check)], check=True)
            promoted = subprocess.check_output(["git", "show", "origin/dek-approved:ingestion/rough/a.md"], cwd=check, text=True)
            self.assertIn("status: promoted", promoted)
            self.assertIn("wiki_target: wiki/x.md", promoted)


class PrepareChangeParentCommitTests(unittest.TestCase):
    """activator.py's activation-ordering check requires a candidate's
    parent_commit to exactly equal the currently active generation's commit.
    parent_commit used to be the review's raw pinned snapshot_commit, which
    drifts forward on every unrelated commit to the branch (an infra/code
    fix, a doc update) -- none of which are reviewed decisions -- so any
    such commit landing between two real decisions permanently blocked the
    later one from ever activating. parent_commit is now computed at publish
    time by walking back through real git history to the nearest commit
    that is itself a previously published decision (identified by both the
    publisher's fixed commit author AND its "publish: " message prefix, so
    an unrelated commit can't spoof one), skipping over anything in between
    that isn't a decision."""

    def _repo(self, root: Path) -> Path:
        repo = root / "repo"
        (repo / "ingestion/rough").mkdir(parents=True)
        (repo / "wiki").mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        return repo

    def _commit(self, repo: Path, *, message: str, author_name: str, author_email: str) -> str:
        subprocess.run(["git", "-c", f"user.name={author_name}", "-c", f"user.email={author_email}",
                        "commit", "--allow-empty", "-qm", message], cwd=repo, check=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    def _rough(self, repo: Path, name: str) -> tuple[str, str]:
        text = "---\nstatus: pending_review\nwiki_target:\n---\n\nbody\n"
        (repo / "ingestion/rough" / name).write_text(text, encoding="utf-8")
        subprocess.run(["git", "add", "--", f"ingestion/rough/{name}"], cwd=repo, check=True)
        return text, "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()

    def test_parent_commit_skips_over_intervening_non_decision_commits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); repo = self._repo(root)
            text, rough_sha256 = self._rough(repo, "a.md")
            self._commit(repo, message="init", author_name="t", author_email="t@i")
            decision_commit = self._commit(repo, message="publish: decision-A", author_name="DEK Publisher", author_email="publisher@invalid")
            self._commit(repo, message="deploy: unrelated code fix 1", author_name="root", author_email="root@host")
            self._commit(repo, message="deploy: unrelated code fix 2", author_name="root", author_email="root@host")
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()

            key = Ed25519PrivateKey.generate()
            publisher = ReleasePublisher(str(repo), key, root / "missing-credential", test_only_local_origin=True)
            decision = {"decision_id": "d" * 20, "action": "approve",
                        "snapshot_commit": commit, "snapshot_tree": tree,
                        "rough_path": "ingestion/rough/a.md", "rough_sha256": rough_sha256,
                        "wiki_path": "wiki/x.md", "candidate_markdown": "# x\n"}
            approval = publisher.prepare_change(root / "prepared", decision)
            self.assertEqual(approval["parent_commit"], decision_commit)

    def test_parent_commit_ignores_a_spoofed_message_from_the_wrong_author(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); repo = self._repo(root)
            text, rough_sha256 = self._rough(repo, "a.md")
            self._commit(repo, message="init", author_name="t", author_email="t@i")
            real_decision_commit = self._commit(repo, message="publish: decision-A", author_name="DEK Publisher", author_email="publisher@invalid")
            self._commit(repo, message="publish: fake-decision", author_name="someone-else", author_email="someone@else.invalid")
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()

            key = Ed25519PrivateKey.generate()
            publisher = ReleasePublisher(str(repo), key, root / "missing-credential", test_only_local_origin=True)
            decision = {"decision_id": "d" * 20, "action": "approve",
                        "snapshot_commit": commit, "snapshot_tree": tree,
                        "rough_path": "ingestion/rough/a.md", "rough_sha256": rough_sha256,
                        "wiki_path": "wiki/x.md", "candidate_markdown": "# x\n"}
            approval = publisher.prepare_change(root / "prepared", decision)
            self.assertEqual(approval["parent_commit"], real_decision_commit)

    def test_parent_commit_is_omitted_for_the_first_ever_decision(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); repo = self._repo(root)
            text, rough_sha256 = self._rough(repo, "a.md")
            self._commit(repo, message="init", author_name="t", author_email="t@i")
            self._commit(repo, message="deploy: unrelated code fix", author_name="root", author_email="root@host")
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()

            key = Ed25519PrivateKey.generate()
            publisher = ReleasePublisher(str(repo), key, root / "missing-credential", test_only_local_origin=True)
            decision = {"decision_id": "d" * 20, "action": "approve",
                        "snapshot_commit": commit, "snapshot_tree": tree,
                        "rough_path": "ingestion/rough/a.md", "rough_sha256": rough_sha256,
                        "wiki_path": "wiki/x.md", "candidate_markdown": "# x\n"}
            approval = publisher.prepare_change(root / "prepared", decision)
            self.assertNotIn("parent_commit", approval)


class PrepareChangeWikiPathCollisionTests(unittest.TestCase):
    """Two decisions can independently suggest the same wiki_path (the
    combobox suggests "next free number" against each reviewer's own pinned
    snapshot, so two decisions reviewed close together never see each
    other's pick). Nothing used to stop the second one from silently
    overwriting the first one's already-published, unrelated content.
    prepare_change() now refuses whenever the target wiki_path already
    holds different content than what this decision is about to write."""

    def _repo(self, root: Path) -> Path:
        repo = root / "repo"
        (repo / "ingestion/rough").mkdir(parents=True)
        (repo / "wiki").mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        return repo

    def _commit(self, repo: Path, *, message: str, author_name: str, author_email: str) -> str:
        subprocess.run(["git", "-c", f"user.name={author_name}", "-c", f"user.email={author_email}",
                        "commit", "--allow-empty", "-qm", message], cwd=repo, check=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    def _rough(self, repo: Path, name: str) -> tuple[str, str]:
        text = "---\nstatus: pending_review\nwiki_target:\n---\n\nbody\n"
        (repo / "ingestion/rough" / name).write_text(text, encoding="utf-8")
        subprocess.run(["git", "add", "--", f"ingestion/rough/{name}"], cwd=repo, check=True)
        return text, "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _decision(self, repo: Path, *, rough_sha256: str, wiki_path: str, candidate_markdown: str) -> dict:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()
        return {"decision_id": "d" * 20, "action": "approve",
                "snapshot_commit": commit, "snapshot_tree": tree,
                "rough_path": "ingestion/rough/a.md", "rough_sha256": rough_sha256,
                "wiki_path": wiki_path, "candidate_markdown": candidate_markdown}

    def test_refuses_to_overwrite_an_existing_wiki_path_with_different_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); repo = self._repo(root)
            text, rough_sha256 = self._rough(repo, "a.md")
            (repo / "wiki/x.md").write_text("# already published\n", encoding="utf-8")
            subprocess.run(["git", "add", "--", "wiki/x.md"], cwd=repo, check=True)
            self._commit(repo, message="publish: earlier-decision", author_name="DEK Publisher", author_email="publisher@invalid")

            key = Ed25519PrivateKey.generate()
            publisher = ReleasePublisher(str(repo), key, root / "missing-credential", test_only_local_origin=True)
            decision = self._decision(repo, rough_sha256=rough_sha256, wiki_path="wiki/x.md",
                                       candidate_markdown="# a different topic entirely\n")
            with self.assertRaises(BundleError):
                publisher.prepare_change(root / "prepared", decision)

    def test_allows_republishing_byte_identical_content_at_an_existing_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); repo = self._repo(root)
            text, rough_sha256 = self._rough(repo, "a.md")
            (repo / "wiki/x.md").write_text("# same content\n", encoding="utf-8")
            subprocess.run(["git", "add", "--", "wiki/x.md"], cwd=repo, check=True)
            self._commit(repo, message="publish: earlier-decision", author_name="DEK Publisher", author_email="publisher@invalid")

            key = Ed25519PrivateKey.generate()
            publisher = ReleasePublisher(str(repo), key, root / "missing-credential", test_only_local_origin=True)
            decision = self._decision(repo, rough_sha256=rough_sha256, wiki_path="wiki/x.md",
                                       candidate_markdown="# same content\n")
            approval = publisher.prepare_change(root / "prepared", decision)
            self.assertIn("commit", approval)

    def test_allows_a_brand_new_wiki_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); repo = self._repo(root)
            text, rough_sha256 = self._rough(repo, "a.md")
            self._commit(repo, message="init", author_name="t", author_email="t@i")

            key = Ed25519PrivateKey.generate()
            publisher = ReleasePublisher(str(repo), key, root / "missing-credential", test_only_local_origin=True)
            decision = self._decision(repo, rough_sha256=rough_sha256, wiki_path="wiki/new.md",
                                       candidate_markdown="# brand new\n")
            approval = publisher.prepare_change(root / "prepared", decision)
            self.assertIn("commit", approval)


class ActivationBootstrapAncestryTests(unittest.TestCase):
    """The very first real (decision-derived) release published after a
    from-source seed will always carry a parent_commit far ahead of the
    seed's frozen commit: the seed's commit reflects whatever the repo's
    HEAD was at bootstrap time, and every infrastructure commit since then
    (none of them reviewed decisions) has moved the repo HEAD -- and thus
    every real decision's snapshot_commit -- forward without ever touching
    the seed. Requiring parent_commit == seed.commit would make the very
    first activation impossible forever. The chain only needs to be exact
    once a real decision is live: every subsequent decision must still
    chain strictly off the previous decision's own commit."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = ActivatorConfig.under(Path(self.temp.name)); self.config.prepare()
        self.activator = Activator(self.config, proof_reader=lambda kind, expected: dict(expected))

    def tearDown(self): self.temp.cleanup()

    def _seed_active(self, *, commit: str) -> dict:
        descriptor = {"schema_version":2, "sequence":1, "nonce":"seed-0000001", "generation":"seed-genesis-0000001",
                      "previous_generation":None, "commit":commit, "tree":"2"*40, "bundle_sha256":"3"*64,
                      "artifacts":{"dek-kb.json":"4"*64, "site/index.html":"5"*64}}
        activator_atomic_json(self.config.active, descriptor)
        return descriptor

    def _decision_release(self, generation: str, *, sequence: int, previous_generation: str | None,
                           commit: str, parent_commit: str) -> Path:
        release = self.config.build_inbox / generation
        (release / "site").mkdir(parents=True)
        (release / "site/index.html").write_text(generation, encoding="utf-8")
        (release / "dek-kb.json").write_text('{"version":4,"documents":[]}', encoding="utf-8")
        metadata = {"schema_version":2, "sequence":sequence, "nonce":"nonce-"+generation+"-12345678",
                    "generation":generation, "previous_generation":previous_generation,
                    "commit":commit, "tree":"6"*40, "bundle_sha256":"7"*64,
                    "artifacts":{"dek-kb.json":file_digest(release/"dek-kb.json"), "site/index.html":file_digest(release/"site/index.html")},
                    "decision_id":"decision-"+generation, "decision_sha256":"8"*64, "origin":"review",
                    "parent_commit":parent_commit}
        (release / "release.json").write_text(json.dumps(metadata), encoding="utf-8")
        return release

    def test_order_candidates_bootstraps_past_a_non_decision_derived_seed(self):
        seed = self._seed_active(commit="a"*40)
        release = self._decision_release("gen-real-1", sequence=2, previous_generation="seed-genesis-0000001",
                                          commit="d"*40, parent_commit="9"*40)
        metadata = json.loads((release/"release.json").read_text())
        ordered = order_candidates_by_ancestry([(metadata, release)], seed)
        self.assertEqual([path.name for _, path in ordered], ["gen-real-1"])

    def test_activation_bootstraps_past_a_non_decision_derived_seed_commit_mismatch(self):
        self._seed_active(commit="a"*40)
        release = self._decision_release("gen-real-1", sequence=2, previous_generation="seed-genesis-0000001",
                                          commit="d"*40, parent_commit="9"*40)
        result = self.activator.activate(release)
        self.assertEqual(result["generation"], "gen-real-1")
        self.assertEqual(self.activator._read_active()["generation"], "gen-real-1")

    def test_activation_still_enforces_strict_ancestry_between_two_real_decisions(self):
        self._seed_active(commit="a"*40)
        first = self._decision_release("gen-real-1", sequence=2, previous_generation="seed-genesis-0000001",
                                        commit="d"*40, parent_commit="9"*40)
        self.activator.activate(first)
        second = self._decision_release("gen-real-2", sequence=3, previous_generation="gen-real-1",
                                         commit="e"*40, parent_commit="f"*40)
        with self.assertRaisesRegex(ActivationError, "publication ancestry mismatch"):
            self.activator.activate(second)


class ActivateCandidatesDiagnosticsTests(unittest.TestCase):
    """Same masking problem fixed twice already this session in
    builder_entrypoint.py and publisher_entrypoint.py: activate_candidates()
    only logged error_type (e.g. "ActivationError", with no message), and
    dek-activator.service's journal gave no way to tell "fresh web proof
    mismatch" apart from "publication ancestry mismatch" apart from any
    other cause -- all looked identical from the outside."""

    def test_activate_candidates_prints_the_real_traceback_on_a_retryable_failure(self):
        from deploy.activator_entrypoint import activate_candidates

        class FailingActivator:
            def activate(self, candidate):
                raise ActivationError("fresh web proof mismatch")

        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            candidate = Path(td) / "cand"; candidate.mkdir()
            with redirect_stderr(stderr):
                with self.assertRaises(ActivationError):
                    activate_candidates(FailingActivator(), [({}, candidate)])
        self.assertIn("fresh web proof mismatch", stderr.getvalue())


class PublishIdempotencyTests(unittest.TestCase):
    """process_decision() calls publish() unconditionally on every publisher
    run for every decision still in the approved queue -- by design, per
    publish()'s own docstring ("re-verifies the signed bundle before an
    idempotent push"). But publish() unconditionally deleted the existing
    activation-ready gate FIRST, then attempted a fresh push; if that push
    then failed (non-fast-forward, because origin/main had moved on for any
    reason -- another decision, an unrelated commit), the gate was gone and
    never recreated, permanently stranding an already fully, successfully
    published decision at the activation step. Live symptom: a decision
    published cleanly, then a later unrelated publisher run (triggered by my
    own subsequent code pushes) silently destroyed its gate.

    A first attempt at fixing this compared the whole gate (including its
    queue_snapshot) to decide whether to skip re-pushing -- but queue_snapshot
    is expected to drift on every single new decision appended to the queue,
    completely unrelated to this release, so that comparison essentially
    never matched in a live system with more than one decision ever
    published: it still forced a doomed re-push of an already-published
    commit on every single run. The real fix lives in _push_remote() itself:
    a rejected push whose commit is provably already an ancestor of
    origin/main's current tip is success, not failure, and the gate is then
    always safely recreated with a fresh queue_snapshot regardless."""

    def _origin(self, root: Path) -> Path:
        # A real remote (a genuine GitHub repo, in production) has no
        # working tree, so an ordinary push to its current branch is never
        # refused the way a non-bare repo's `receive.denyCurrentBranch`
        # default refuses it. A bare repo here is what actually matches
        # that, instead of a checked-out repo publish() would never be
        # able to push into more than once in reality either.
        work = root / "origin-work"
        (work / "ingestion/rough").mkdir(parents=True)
        (work / "wiki").mkdir()
        text = "---\nstatus: pending_review\nwiki_target:\n---\n\nbody\n"
        (work / "ingestion/rough/a.md").write_text(text, encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True)
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@i", "commit", "-qm", "init"], cwd=work, check=True)
        origin = root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "push", "-q", str(origin), "main"], cwd=work, check=True)
        return origin

    def _checkout(self, root: Path, origin: Path, name: str) -> Path:
        checkout = root / name
        subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
        return checkout

    def _publish_a_real_decision(self, root: Path, origin: Path, key):
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=origin, text=True).strip()
        tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=origin, text=True).strip()
        rough_bytes = subprocess.check_output(["git", "show", "HEAD:ingestion/rough/a.md"], cwd=origin)
        rough_sha256 = "sha256:" + hashlib.sha256(rough_bytes).hexdigest()
        decision = {"decision_id": "d" * 20, "action": "approve",
                    "snapshot_commit": commit, "snapshot_tree": tree,
                    "rough_path": "ingestion/rough/a.md", "rough_sha256": rough_sha256,
                    "wiki_path": "wiki/x.md", "candidate_markdown": "# x\n"}
        publisher = ReleasePublisher(str(origin), key, root / "missing-credential", test_only_local_origin=True)
        package = root / "package"
        approval = publisher.prepare_change(package, decision)
        (package / "site").mkdir()
        (package / "site/index.html").write_text("ok", encoding="utf-8")
        (package / "dek-kb.json").write_text('{"version":4,"documents":[]}', encoding="utf-8")
        artifacts = {"dek-kb.json": hashlib.sha256((package / "dek-kb.json").read_bytes()).hexdigest(),
                     "site/index.html": hashlib.sha256((package / "site/index.html").read_bytes()).hexdigest()}
        generation = f"{approval['decision_id']}-{approval['nonce']}"
        claimed = {**approval, "generation": generation, "artifacts": artifacts}
        (package / "release.json").write_text(json.dumps(claimed, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        publisher.finalize(package)
        publisher.publish(package)
        return publisher, package

    def test_a_second_publish_after_origin_advances_leaves_an_already_valid_gate_untouched(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            origin = self._origin(root)
            key = Ed25519PrivateKey.generate()
            publisher, package = self._publish_a_real_decision(root, origin, key)

            gate_before = json.loads((package / "activation-ready.json").read_bytes())
            self.assertTrue(gate_before)

            # Something else lands on origin/main -- another decision, an
            # unrelated infra commit -- after this decision already published.
            other = self._checkout(root, origin, "other-checkout")
            subprocess.run(["git", "-c", "user.name=other", "-c", "user.email=o@i", "commit", "--allow-empty", "-q", "-m", "unrelated"],
                           cwd=other, check=True)
            subprocess.run(["git", "push", "-q", str(origin), "main"], cwd=other, check=True)

            # A later publisher run re-processes this same already-published
            # decision (process_decision() has no "already done" memory of
            # its own and calls publish() unconditionally every time). This
            # must not raise -- the old, already-pushed commit is provably
            # an ancestor of origin/main's new tip, so there is nothing left
            # to actually push.
            publisher.publish(package)

            # A fresh, valid gate for the same release exists afterward --
            # not necessarily byte-identical (queue_snapshot legitimately
            # changes whenever anything else is appended to the queue), but
            # for the exact same commit/tree/generation.
            import deploy.release_bundle as rb
            gate_after = json.loads((package / "activation-ready.json").read_bytes())
            for field in ("generation", "commit", "tree", "bundle_sha256"):
                self.assertEqual(gate_after[field], gate_before[field])
            key.public_key().verify((package / "activation-ready.sig").read_bytes(), rb._canonical_activation_ready(gate_after))

    def test_a_second_publish_with_a_grown_queue_snapshot_still_succeeds(self):
        # The actual live regression: queue_snapshot legitimately changes on
        # every single new decision appended to the queue, completely
        # unrelated to this release. A first attempt at the idempotency fix
        # compared the whole gate (queue_snapshot included) to decide
        # whether to skip re-pushing -- so this never matched in a live
        # system with more than one decision ever published, and it forced
        # a doomed re-push of an already-published commit on every run.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            origin = self._origin(root)
            key = Ed25519PrivateKey.generate()
            publisher, package = self._publish_a_real_decision(root, origin, key)

            other = self._checkout(root, origin, "other-checkout")
            subprocess.run(["git", "-c", "user.name=other", "-c", "user.email=o@i", "commit", "--allow-empty", "-q", "-m", "unrelated"],
                           cwd=other, check=True)
            subprocess.run(["git", "push", "-q", str(origin), "main"], cwd=other, check=True)

            grown_snapshot = {"decision_queue_sha256": "1" * 64, "decision_queue_size": 999}
            publisher.publish(package, queue_snapshot=grown_snapshot)

            gate = json.loads((package / "activation-ready.json").read_bytes())
            self.assertEqual(gate["decision_queue_sha256"], "1" * 64)
            self.assertEqual(gate["decision_queue_size"], 999)

    def test_a_first_time_publish_still_creates_a_fresh_valid_gate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            origin = self._origin(root)
            key = Ed25519PrivateKey.generate()
            publisher, package = self._publish_a_real_decision(root, origin, key)
            gate = json.loads((package / "activation-ready.json").read_text(encoding="utf-8"))
            self.assertEqual(gate["status"], "pushed")
            key.public_key().verify((package / "activation-ready.sig").read_bytes(),
                                    __import__("deploy.release_bundle", fromlist=["_canonical_activation_ready"])._canonical_activation_ready(gate))
