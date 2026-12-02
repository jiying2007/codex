"""Host cutover preparation: private WAL-safe backup and disposable restore."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from unittest import mock

from tools.codex_assets.feishu_engineering_agent.migration import (
    MigrationPlan, MigrationRejected, ensure_engineering_migrated,
)
from tools.codex_assets.feishu_engineering_agent.migration_cli import main


class MigrationContractTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="fea-migration-")
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.db = self.root / "bot-state.sqlite3"
        self.spool = self.root / "feishu-pending-jobs"
        self.spool.mkdir(mode=0o700)
        self.payload = self.spool / "job_1.json"
        self.payload.write_text("sensitive-ephemeral-test-message", encoding="utf-8")
        self.payload.chmod(0o600)
        self.policy = self.root / "private-policy.json"
        self.policy.write_text('{"secret":"test-only-credential"}', encoding="utf-8")
        self.policy.chmod(0o600)
        with sqlite3.connect(str(self.db)) as connection:
            connection.execute("CREATE TABLE jobs(id INTEGER PRIMARY KEY,state TEXT)")
            connection.execute("INSERT INTO jobs VALUES (1,'queued')")
        self.db.chmod(0o600)
        self.plan = MigrationPlan(self.db, self.spool, self.policy)

    def test_inspection_backup_rehearsal_does_not_change_source(self):
        inspected = self.plan.inspect()
        self.assertEqual(1, inspected["spool_count"])
        self.assertFalse(inspected["no_second_consumer_proven"])
        target = self.root / "archive-1"
        receipt = self.plan.backup(target)
        self.assertFalse(receipt["restored"])
        self.assertEqual(0, target.stat().st_mode & 0o077)
        self.assertTrue(MigrationPlan.verify_backup(target)["valid"])
        self.assertTrue(MigrationPlan.rehearse_restore(target)["restore_rehearsed"])
        with sqlite3.connect(str(self.db)) as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        self.assertEqual("sensitive-ephemeral-test-message",
                         self.payload.read_text(encoding="utf-8"))
        manifest = (target / "manifest.json").read_text(encoding="utf-8")
        self.assertNotIn("test-only-credential", manifest)
        self.assertNotIn("sensitive-ephemeral", manifest)
        with self.assertRaises(MigrationRejected):
            self.plan.backup(target)

    def _attachment_fixture(self, state="ready", kind="file"):
        from tools.codex_assets.feishu_engineering_agent.attachments import ensure_schema
        directory = self.root / "feishu-attachments"
        directory.mkdir(mode=0o700,exist_ok=True)
        identity = "a"*32
        data = b"private attachment or artifact bytes"
        with sqlite3.connect(str(self.db)) as db:
            ensure_schema(db)
            db.execute("INSERT INTO engineering_attachments "
                       "(attachment_id,context_id,tenant,chat,actor,message_id,repository,kind,name,key_sha256,state,size,sha256,created_at,expires_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (identity,"c","t","chat","actor","m","repo",kind,"report.log","b"*64,state,
                        len(data),hashlib.sha256(data).hexdigest(),1,2))
        path = directory / identity
        path.write_bytes(data)
        path.chmod(0o600)
        return path

    def test_committed_attachment_bytes_are_paired_with_db_and_restored(self):
        source = self._attachment_fixture(kind="artifact")
        target = self.root / "paired-attachment"
        self.assertEqual(1,self.plan.inspect()["attachment_count"])
        self.assertEqual(1,self.plan.backup(target)["attachment_count"])
        restored = MigrationPlan.rehearse_restore(target)
        self.assertEqual(1,restored["attachment_count"])
        backup = target / "feishu-attachments" / source.name
        self.assertEqual(source.read_bytes(),backup.read_bytes())
        self.assertEqual(0,backup.stat().st_mode & 0o077)
        manifest = json.loads((target/"manifest.json").read_text())
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(),
                         manifest["files"]["feishu-attachments/"+source.name])
        backup.write_bytes(b"tamper")
        with self.assertRaises(MigrationRejected):
            MigrationPlan.rehearse_restore(target)
        self.assertEqual(b"private attachment or artifact bytes",source.read_bytes())

    def test_attachment_missing_or_unreconciled_bytes_block_backup(self):
        path = self._attachment_fixture()
        path.unlink()
        with self.assertRaisesRegex(MigrationRejected,"missing"):
            self.plan.backup(self.root/"missing-paired")
        path.write_bytes(b"private attachment or artifact bytes")
        path.chmod(0o600)
        extra = path.with_name(path.name+".part")
        extra.write_bytes(b"unfinished")
        extra.chmod(0o600)
        with self.assertRaisesRegex(MigrationRejected,"unreconciled"):
            self.plan.backup(self.root/"orphan-paired")
        extra.unlink()
        with sqlite3.connect(str(self.db)) as db:
            db.execute("UPDATE engineering_attachments SET state='receiving'")
        with self.assertRaisesRegex(MigrationRejected,"unfinished"):
            self.plan.backup(self.root/"receiving-paired")
        self.assertTrue(path.exists())

    def test_unpublished_stage_requires_operator_reconciliation(self):
        stage = self.root/"feishu-output-staging"
        stage.mkdir(mode=0o700)
        task = stage/"task-1"
        task.mkdir(mode=0o700)
        pending = task/"report.log"
        pending.write_bytes(b"unknown effect")
        pending.chmod(0o600)
        with self.assertRaisesRegex(MigrationRejected,"unpublished"):
            self.plan.backup(self.root/"unpublished-paired")
        self.assertTrue(pending.exists())

    def _native_fixture(self):
        home=self.root/"dedicated-codex"
        home.mkdir(mode=0o700)
        thread="018f0000-0000-7000-8000-000000000011"
        cwd="/srv/fixture-worktree"
        rollout=home/"sessions/2026/12/02"/("rollout-2026-12-02T00-00-00-"+thread+".jsonl")
        rollout.parent.mkdir(mode=0o700,parents=True)
        rollout.write_text(json.dumps({"type":"session_meta","payload":{"id":thread,"cwd":cwd}})+"\n"+
                           json.dumps({"type":"response_item","payload":{"type":"message","role":"assistant",
                               "content":[{"type":"output_text","text":"private synthetic history"}]}})+"\n",
                           encoding="utf-8")
        rollout.chmod(0o600)
        (home/"empty").mkdir(mode=0o700)
        (home/"bin").mkdir(mode=0o700)
        helper=home/"bin"/"fixture"
        helper.write_bytes(b"synthetic executable bytes")
        helper.chmod(0o700)
        state=home/"state_5.sqlite"
        with sqlite3.connect(str(state)) as db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO threads VALUES (?)",(thread,))
        state.chmod(0o600)
        with sqlite3.connect(str(self.db)) as db:
            db.execute("CREATE TABLE engineering_context_tasks(thread_id TEXT,cwd TEXT,codex_home TEXT)")
            db.execute("INSERT INTO engineering_context_tasks VALUES (?,?,?)",(thread,cwd,str(home)))
            db.execute("CREATE TABLE engineering_native_turns(thread_id TEXT,status TEXT)")
            db.execute("INSERT INTO engineering_native_turns VALUES (?,'completed')",(thread,))
        self.policy.write_text(json.dumps({"agent_codex_home":str(home)}),encoding="utf-8")
        return home,rollout,thread,cwd

    def test_native_history_is_paired_with_exact_thread_and_sqlite(self):
        home,rollout,thread,cwd=self._native_fixture()
        before=rollout.read_bytes()
        inspected=self.plan.inspect()
        self.assertTrue(inspected["native_home_present"])
        self.assertEqual(1,inspected["native_thread_count"])
        self.assertEqual(3,inspected["native_file_count"])
        target=self.root/"paired-native"
        receipt=self.plan.backup(target)
        self.assertEqual(1,receipt["native_thread_count"])
        dest=target/"native-codex-home"
        manifest=json.loads((target/"manifest.json").read_text())
        self.assertEqual(hashlib.sha256(before).hexdigest(),manifest["files"][
            "native-codex-home/"+rollout.relative_to(home).as_posix()])
        self.assertNotIn("private synthetic history",json.dumps(manifest))
        self.assertTrue((dest/"empty").is_dir())
        self.assertEqual(0o700,(dest/"bin/fixture").stat().st_mode&0o777)
        self.assertEqual(0o600,(dest/rollout.relative_to(home)).stat().st_mode&0o777)
        restored=MigrationPlan.rehearse_restore(target)
        self.assertTrue(restored["restore_rehearsed"])
        self.assertEqual(1,restored["native_thread_count"])
        self.assertFalse(restored["native_resume_exercised"])
        self.assertEqual(before,rollout.read_bytes())
        (dest/rollout.relative_to(home)).write_text("changed")
        with self.assertRaises(MigrationRejected):
            MigrationPlan.rehearse_restore(target)
        self.assertEqual(before,rollout.read_bytes())

    def test_recorded_native_history_cannot_be_omitted_or_substituted(self):
        home,rollout,thread,cwd=self._native_fixture()
        original=rollout.read_bytes()
        self.policy.write_text("{}")
        with self.assertRaisesRegex(MigrationRejected,"configured native home"):
            self.plan.inspect()
        other=self.root/"other-native"
        other.mkdir(mode=0o700)
        self.policy.write_text(json.dumps({"agent_codex_home":str(other)}))
        with self.assertRaisesRegex(MigrationRejected,"configured native home"):
            self.plan.inspect()
        self.policy.write_text(json.dumps({"agent_codex_home":str(home)}))
        rollout.unlink()
        with self.assertRaisesRegex(MigrationRejected,"rollout is missing"):
            self.plan.backup(self.root/"native-missing")
        rollout.write_text(json.dumps({"type":"session_meta","payload":{"id":thread,"cwd":"/wrong"}})+"\n")
        with self.assertRaisesRegex(MigrationRejected,"workspace mismatch"):
            self.plan.inspect()
        rollout.write_bytes(original)
        duplicate=home/"archived_sessions"
        duplicate.mkdir(mode=0o700)
        (duplicate/rollout.name).write_bytes(original)
        with self.assertRaisesRegex(MigrationRejected,"workspace mismatch"):
            self.plan.inspect()

    def test_native_home_rejects_credentials_links_mount_overlap_and_partial_inventory(self):
        home,rollout,thread,cwd=self._native_fixture()
        auth=home/"auth.json"
        auth.write_text("{}")
        with self.assertRaisesRegex(MigrationRejected,"personal credential"):
            self.plan.inspect()
        auth.unlink()
        link=home/"linked"
        link.symlink_to(rollout)
        with self.assertRaisesRegex(MigrationRejected,"unsafe native home"):
            self.plan.inspect()
        link.unlink()
        os.link(rollout,link)
        with self.assertRaisesRegex(MigrationRejected,"native home file"):
            self.plan.inspect()
        link.unlink()
        with self.assertRaisesRegex(MigrationRejected,"inside native home"):
            self.plan.backup(home/"archive")
        # Make the recorded binding agree with the deliberately unsafe
        # configured path, so the overlap guard itself is exercised.
        with sqlite3.connect(str(self.db)) as db:
            db.execute("UPDATE engineering_context_tasks SET codex_home=?",(str(self.root),))
        self.policy.write_text(json.dumps({"agent_codex_home":str(self.root)}))
        with self.assertRaisesRegex(MigrationRejected,"overlaps"):
            self.plan.inspect()

    def test_native_wal_is_restored_without_opening_live_native_database(self):
        home,rollout,thread,cwd=self._native_fixture()
        state=home/"state_5.sqlite"
        with contextlib.closing(sqlite3.connect(str(state))) as live:
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("INSERT INTO threads VALUES ('fixture-wal-row')")
            live.commit()
            wal=state.with_name(state.name+"-wal")
            self.assertTrue(wal.exists())
            # Controlled fixture: keep a connection open only to preserve the
            # WAL; no further writes occur during this snapshot.
            target=self.root/"native-wal-backup"
            self.plan.backup(target)
            self.assertTrue((target/"native-codex-home"/wal.name).exists())
            self.assertTrue(MigrationPlan.rehearse_restore(target)["restore_rehearsed"])
            self.assertEqual(2,live.execute("SELECT COUNT(*) FROM threads").fetchone()[0])

    def test_restore_includes_spool_manifest_and_empty_spool(self):
        nested = self.spool / "manifest.json"
        nested.write_text("fixture-spool-payload", encoding="utf-8")
        nested.chmod(0o600)
        target = self.root / "nested-manifest"
        self.plan.backup(target)
        from tools.codex_assets.feishu_engineering_agent import migration
        with mock.patch.object(migration.shutil, "copyfile", wraps=migration.shutil.copyfile) as copier:
            restored = MigrationPlan.rehearse_restore(target)
        copied = {pathlib.Path(call.args[0]).relative_to(target).as_posix()
                  for call in copier.call_args_list}
        self.assertIn("spool/manifest.json", copied)
        self.assertNotIn("manifest.json", copied)
        self.assertEqual(restored["verified_files"], len(copied))
        nested.unlink()
        self.payload.unlink()
        empty_target = self.root / "empty-spool"
        self.plan.backup(empty_target)
        self.assertEqual(0, MigrationPlan.verify_backup(empty_target)["spool_count"])
        self.assertTrue(MigrationPlan.rehearse_restore(empty_target)["restore_rehearsed"])

    def test_backup_verification_rejects_special_and_unexpected_entries(self):
        target = self.root / "strict-tree"
        self.plan.backup(target)
        fifo = target / "spool" / "unmanifested"
        os.mkfifo(str(fifo), 0o600)
        with self.assertRaises(MigrationRejected):
            MigrationPlan.verify_backup(target)
        fifo.unlink()
        unexpected = target / "unmanifested-dir"
        unexpected.mkdir(mode=0o700)
        with self.assertRaises(MigrationRejected):
            MigrationPlan.verify_backup(target)
        unexpected.rmdir()
        (target / "spool").chmod(0o755)
        with self.assertRaises(MigrationRejected):
            MigrationPlan.verify_backup(target)

    def test_manifest_spool_count_must_match_verified_files(self):
        target = self.root / "incorrect-count"
        self.plan.backup(target)
        manifest_file = target / "manifest.json"
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        for bad in (True, 0, 2, "1"):
            manifest["spool_count"] = bad
            manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(MigrationRejected, "spool count mismatch"):
                MigrationPlan.verify_backup(target)

    def test_backup_rejects_nonprivate_parent_before_creation(self):
        parent = self.root / "shared-parent"
        parent.mkdir(mode=0o755)
        parent.chmod(0o755)
        target = parent / "backup"
        with self.assertRaisesRegex(MigrationRejected, "owner-private"):
            self.plan.backup(target)
        self.assertFalse(target.exists())

    def test_symlinked_parent_is_rejected_for_sources_and_startup_gate(self):
        real = self.root / "real-private"
        real.mkdir(mode=0o700)
        real_db = real / "bot-state.sqlite3"
        with sqlite3.connect(str(real_db)) as db:
            db.execute("CREATE TABLE jobs(id INTEGER PRIMARY KEY,state TEXT)")
        real_db.chmod(0o600)
        real_spool = real / "spool"
        real_spool.mkdir(mode=0o700)
        alias = self.root / "private-alias"
        alias.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(MigrationRejected, "real directory"):
            MigrationPlan(alias / real_db.name, alias / "spool", self.policy)
        with self.assertRaisesRegex(MigrationRejected, "real directory"):
            ensure_engineering_migrated(alias / real_db.name)

    def test_private_policy_parent_symlink_is_rejected(self):
        real = self.root / "private-config"
        real.mkdir(mode=0o700)
        policy = real / "policy.json"
        policy.write_text("{}", encoding="utf-8")
        policy.chmod(0o600)
        alias = self.root / "config-alias"
        alias.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(MigrationRejected, "real directory"):
            MigrationPlan(self.db, self.spool, alias / "policy.json")

    def test_backup_parent_rejects_symlinks_and_writable_ancestors(self):
        real = self.root / "backup-parent"
        real.mkdir(mode=0o700)
        alias = self.root / "backup-alias"
        alias.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(MigrationRejected, "real directory"):
            self.plan.backup(alias / "cutover")
        self.assertFalse((real / "cutover").exists())

        shared = self.root / "shared-ancestor"
        shared.mkdir(mode=0o700)
        private_child = shared / "private"
        private_child.mkdir(mode=0o700)
        shared.chmod(0o777)
        with self.assertRaisesRegex(MigrationRejected, "group/world writable"):
            self.plan.backup(private_child / "cutover")
        self.assertFalse((private_child / "cutover").exists())

    def test_tampered_backup_and_symlink_source_fail_closed(self):
        target = self.root / "archive-2"
        self.plan.backup(target)
        (target / "spool" / "job_1.json").write_text("tampered", encoding="utf-8")
        with self.assertRaises(MigrationRejected):
            MigrationPlan.verify_backup(target)
        self.payload.unlink()
        self.payload.symlink_to(self.policy)
        with self.assertRaises(MigrationRejected):
            self.plan.inspect()

    def test_backup_preserves_both_linked_ledgers_and_private_environment(self):
        agent = self.root / "feishu-engineering-agent.sqlite3"
        env = self.root / "private.env"
        env.write_text("FIXTURE_VALUE=private-value\n", encoding="utf-8")
        env.chmod(0o600)
        with contextlib.closing(sqlite3.connect(str(self.db))) as db:
            db.executescript("""
                CREATE TABLE tasks(id INTEGER PRIMARY KEY,repository TEXT,sender_open_id TEXT,mode TEXT);
                INSERT INTO tasks VALUES (1,'codex','agent:1000','explain');
                CREATE TABLE agent_run_task_links(agent_run_id TEXT,task_id INTEGER,unix_uid INTEGER);
                INSERT INTO agent_run_task_links VALUES ('fixture-run',1,1000);
            """)
            db.commit()
        descriptor = os.open(str(agent), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        with contextlib.closing(sqlite3.connect(str(agent))) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE fea_runs(run_id TEXT PRIMARY KEY,repo TEXT,mode TEXT)")
            db.execute("INSERT INTO fea_runs VALUES ('fixture-run','codex','read')")
            db.commit()
            agent.chmod(0o600)
            plan = MigrationPlan(self.db, self.spool, self.policy, env)
            target = self.root / "paired-backup"
            receipt = plan.backup(target)
            self.assertTrue(receipt["agent_ledger_present"])
            self.assertEqual(1, receipt["linked_run_count"])
            self.assertEqual(1, MigrationPlan.verify_backup(target)["linked_run_count"])
            restored = MigrationPlan.rehearse_restore(target)
            self.assertTrue(restored["agent_ledger_present"])
            self.assertEqual(1, restored["linked_run_count"])
            self.assertEqual(env.read_bytes(), (target / "environment.private").read_bytes())
            self.assertNotIn("private-value", (target / "manifest.json").read_text())
        # A paired backup must not silently drop the new ledger.
        agent.unlink()
        with self.assertRaisesRegex(MigrationRejected, "matching AgentRun"):
            self.plan.backup(self.root / "missing-agent-backup")

    def test_mismatched_linked_run_rejects_backup(self):
        agent = self.root / "feishu-engineering-agent.sqlite3"
        with contextlib.closing(sqlite3.connect(str(self.db))) as db:
            db.executescript("""
                CREATE TABLE tasks(id INTEGER PRIMARY KEY,repository TEXT,sender_open_id TEXT,mode TEXT);
                INSERT INTO tasks VALUES (1,'codex','agent:1000','edit');
                CREATE TABLE agent_run_task_links(agent_run_id TEXT,task_id INTEGER,unix_uid INTEGER);
                INSERT INTO agent_run_task_links VALUES ('fixture-run',1,1000);
            """)
            db.commit()
        with contextlib.closing(sqlite3.connect(str(agent))) as db:
            db.execute("CREATE TABLE fea_runs(run_id TEXT PRIMARY KEY,repo TEXT,mode TEXT)")
            db.execute("INSERT INTO fea_runs VALUES ('fixture-run','other','edit')")
            db.commit()
        agent.chmod(0o600)
        with self.assertRaisesRegex(MigrationRejected, "snapshot linkage mismatch"):
            self.plan.backup(self.root / "mismatched-backup")

    def test_optional_sqlite_sidecars_may_disappear_but_main_db_must_exist(self):
        from tools.codex_assets.feishu_engineering_agent.migration import _private_database
        wal = self.db.with_name(self.db.name+"-wal")
        shm = self.db.with_name(self.db.name+"-shm")
        # Force the exact existence-check/lstat race independently of scheduling.
        # A stat of a disappearing optional sidecar must not fail intake.
        for path in (wal,shm):
            path.write_bytes(b"fixture")
            path.chmod(0o600)
        lstat = pathlib.Path.lstat
        def disappearing(path,*args,**kwargs):
            if path in (wal,shm):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                raise FileNotFoundError(str(path))
            return lstat(path,*args,**kwargs)
        with mock.patch.object(pathlib.Path,"lstat",disappearing):
            _private_database(self.db)
        self.assertTrue(self.db.exists())
        # A dangling sidecar symlink is present and unsafe, never optional.
        wal.symlink_to(self.root/"missing-target")
        with self.assertRaisesRegex(MigrationRejected,"owner-private"):
            _private_database(self.db)
        wal.unlink()
        self.db.unlink()
        with self.assertRaisesRegex(MigrationRejected,"required private source file is missing"):
            _private_database(self.db)

    def test_wal_and_shm_must_be_private_before_reading_or_backing_up(self):
        with contextlib.closing(sqlite3.connect(str(self.db))) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO jobs VALUES (2,'completed')")
            db.commit()
            for suffix in ("-wal", "-shm"):
                sidecar = self.db.with_name(self.db.name + suffix)
                self.assertTrue(sidecar.exists())
                sidecar.chmod(0o644)
                with self.assertRaisesRegex(MigrationRejected, "owner-private"):
                    self.plan.inspect()
                target=self.root/("unsafe"+suffix)
                with self.assertRaisesRegex(MigrationRejected, "owner-private"):
                    self.plan.backup(target)
                self.assertFalse(target.exists())
                sidecar.chmod(0o600)
        self.assertEqual(1,self.plan.inspect()["spool_count"])

    def test_cutover_gate_never_starts_services(self):
        result = MigrationPlan.cutover_gate(
            backup_verified=True, restore_rehearsed=True,
            old_consumer_stopped=True, singleton_lock_acquired=True,
            callbacks_qualified=False, runtime_qualified=False,
        )
        self.assertFalse(result["can_cutover"])
        self.assertIn("callbacks_qualified", result["missing"])
        self.assertFalse(result["service_changed"])
        self.assertFalse(result["consumer_started"])
        with self.assertRaises(MigrationRejected):
            MigrationPlan.cutover_gate(True, True, True, True, 1, False)

    def test_migration_cli_inspect_backup_and_rehearse(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, main([
                "inspect", "--db", str(self.db), "--spool", str(self.spool),
            ]))
        self.assertEqual(1, json.loads(output.getvalue())["spool_count"])
        target = self.root / "backup_cli"
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                main(["backup", "--db", str(self.db), "--spool", str(self.spool),
                      "--backup-dir", str(target)])
        self.assertFalse(target.exists())
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, main([
                "backup", "--db", str(self.db), "--spool", str(self.spool),
                "--private-policy", str(self.policy), "--backup-dir", str(target),
                "--consumer-paused",
            ]))
        self.assertNotIn("test-only-credential", output.getvalue())
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, main(["rehearse", "--backup-dir", str(target)]))
        self.assertTrue(json.loads(output.getvalue())["restore_rehearsed"])


if __name__ == "__main__":
    unittest.main()
