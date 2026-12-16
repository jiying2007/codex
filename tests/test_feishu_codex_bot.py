from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from tools.codex_assets import feishu_codex_bot
from tools.codex_assets.feishu_agent_mcp import AgentTaskIntake
from tests.feishu_legacy_fixture import insert_legacy_task
from tests.feishu_native_fixture import native_process_fixture


class FakeProcess:
    def __init__(self, stdout: str = "完成\n", returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.terminated = False
        self.killed = False

    def communicate(self, timeout: float = 0) -> object:
        return self.stdout, ""

    def poll(self) -> object:
        return None if not self.terminated else self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float = 0) -> int:
        return self.returncode


class FeishuCodexBotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="feishu-codex-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp))
        (self.tmp / ".git").mkdir()
        self.policy_path = self.tmp / "bot.json"
        self.policy = {
            "schema_version": 1,
            "default_repo": "codex",
            "allowed_open_ids": ["ou_owner"],
            "repositories": {
                "codex": {
                    "path": str(self.tmp),
                    "allowed_modes": ["explain", "review"],
                    "allowed_open_ids": [],
                }
            },
            "worker_count": 2,
            "queue_size": 4,
            "rate_limit_count": 2,
            "rate_limit_window_sec": 60,
            "reply_chunk_chars": 500,
            "state_db": str(self.tmp / "state.sqlite3"),
            "lock_file": str(self.tmp / "bot.lock"),
        }
        self.write_policy()
        self.values = {
            "FEISHU_APP_ID": "cli_test",
            "FEISHU_APP_SECRET": "secret-value",
            "FEISHU_TARGET_CHAT_ID": "oc_target",
            "FEISHU_BOT_NAME": "AI助手",
            "FEISHU_BOT_CONFIG": str(self.policy_path),
        }
        self.agent_home = pathlib.Path(tempfile.mkdtemp(prefix="feishu-agent-home-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.agent_home))
        self.agent_home.chmod(0o700)
        self.agent_key = "fixture-dedicated-test-key"
        budget = mock.patch(
            "tools.codex_assets.feishu_engineering_agent.budget.read_key_info",
            return_value={"key": hashlib.sha256(self.agent_key.encode()).hexdigest(), "info": {
                "key_alias": "fixture-agent", "blocked": False, "budget_duration": None,
                "models": ["fixture-model"], "max_budget": 10, "spend": 1,
            }},
        )
        budget.start()
        self.addCleanup(budget.stop)
        spend = mock.patch(
            "tools.codex_assets.feishu_engineering_agent.budget.read_spend_page",
            side_effect=lambda _url, key, session_id, page: {
                "data": [{"request_id": "fixture-request", "session_id": session_id,
                          "api_key": hashlib.sha256(key.encode()).hexdigest(),
                          "model_group": "fixture-model", "model": "fixture-upstream-model",
                          "status": "success", "spend": "0.01"}],
                "page": page, "page_size": 100, "total": 1, "total_pages": 1,
                "total_is_capped": False,
            },
        )
        spend.start()
        self.addCleanup(spend.stop)

    def write_policy(self) -> None:
        self.policy_path.write_text(json.dumps(self.policy), encoding="utf-8")
        self.policy_path.chmod(0o600)

    def config(self) -> feishu_codex_bot.BotConfig:
        return feishu_codex_bot.BotConfig.from_values(self.values, self.tmp)


    def test_single_private_policy_is_required(self) -> None:
        without_policy = dict(self.values)
        without_policy.pop("FEISHU_BOT_CONFIG")
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "FEISHU_BOT_CONFIG"):
            feishu_codex_bot.BotConfig.from_values(without_policy, self.tmp)
        for key in ("FEISHU_CODEX_WORKDIR", "FEISHU_ALLOWED_OPEN_IDS"):
            with self.subTest(key=key), self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "旧单仓"):
                feishu_codex_bot.BotConfig.from_values(dict(self.values, **{key: "retired"}), self.tmp)
        for key in ("manual_workitems_enabled", "engineering_cards_enabled"):
            with self.subTest(key=key):
                self.policy[key] = False
                self.write_policy()
                with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "退役"):
                    self.config()
                del self.policy[key]

    def test_publication_policy_is_explicit_and_credential_is_private(self) -> None:
        repo = self.policy["repositories"]["codex"]
        repo.update(edit_strategy="worktree", worktree_root=str(self.tmp.parent / (self.tmp.name + "-publish-worktrees")),
                    commit_enabled=True, github_delivery={
                        "repository": "example/app", "base_branch": "main",
                        "required_workflows": [".github/workflows/verify.yml"]})
        self.write_policy()
        self.assertFalse(self.config().repositories["codex"].github_publish_enabled)
        repo["github_delivery"]["publish_enabled"] = "true"
        self.write_policy()
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "布尔值"):
            self.config()
        repo["github_delivery"]["publish_enabled"] = True
        self.write_policy()
        cfg = self.config()
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "GITHUB_WRITE_TOKEN"):
            cfg.validate_runtime()
        self.values["FEISHU_AGENT_GITHUB_WRITE_TOKEN"] = "fixture-github-write-secret"
        cfg = self.config()
        self.assertTrue(cfg.repositories["codex"].github_publish_enabled)
        self.assertNotIn("fixture-github-write-secret", repr(cfg))
        safe = feishu_codex_bot.sanitized_subprocess_env(self.values)
        self.assertNotIn("FEISHU_AGENT_GITHUB_WRITE_TOKEN", safe)
        self.assertNotIn("FEISHU_AGENT_GITHUB_WRITE_TOKEN",
                         feishu_codex_bot.controller_git_environment(self.values))

    def test_publish_control_dispatches_without_model_and_reports_uncertain_state(self) -> None:
        from tools.codex_assets.feishu_engineering_agent.models import InboundEvent
        from tools.codex_assets.feishu_engineering_agent.service import IntakeResult
        self.policy["engineering_enabled"] = True
        self.write_policy()
        cfg = self.config()
        store = feishu_codex_bot.StateStore(cfg.state_db)
        transport, runner = mock.Mock(), mock.Mock()
        bot = feishu_codex_bot.FeishuCodexBot(cfg, transport, runner, store)
        sha = "a" * 40
        event = InboundEvent("feishu_message", "tenant", cfg.target_chat_id,
                             "ou_owner", "om_publish_control", "/publish " + sha)
        result = IntakeResult(True, "", "context", "codex", "publish", sha, "root:om_context")
        with mock.patch.object(bot._link_service, "handle", return_value=result), \
                mock.patch("tools.codex_assets.feishu_engineering_agent.publication.ContextPublication") as factory, \
                mock.patch.object(feishu_codex_bot.threading, "Thread", side_effect=lambda **kwargs:
                    types.SimpleNamespace(start=lambda: kwargs["target"](*kwargs["args"]))):
            factory.return_value.publish.return_value = "已核对发布"
            bot._run_link_message(event, result.topic, frozenset(("codex",)))
            factory.return_value.publish.assert_called_once_with(event, result)
            runner.run.assert_not_called()
            self.assertTrue(bot.jobs.empty())
            transport.send_text.assert_called()
            transport.reset_mock()
            factory.return_value.publish.side_effect = sqlite3.OperationalError("fixture")
            bot._run_link_message(event, result.topic, frozenset(("codex",)))
            reply = transport.send_text.call_args.args[1]
            self.assertIn("发布状态不可用", reply)
            self.assertNotIn("未执行模型或远端写操作", reply)


    def test_long_controls_leave_sdk_loop_after_admission_and_use_bounded_slots(self) -> None:
        from tools.codex_assets.feishu_engineering_agent.models import InboundEvent
        from tools.codex_assets.feishu_engineering_agent.service import IntakeResult
        self.policy.update(engineering_enabled=True, worker_count=1)
        self.write_policy()
        cfg = self.config()
        bot = feishu_codex_bot.FeishuCodexBot(cfg, mock.Mock(), mock.Mock(),
                                            feishu_codex_bot.StateStore(cfg.state_db))
        sha = "a" * 40
        event = InboundEvent("feishu_message", "tenant", cfg.target_chat_id,
                             "ou_owner", "om_async", "/publish " + sha)
        result = IntakeResult(True, "", "context", "codex", "publish", sha, "root:om_context")
        calls, pending = [], []
        def admitted(*args, **kwargs):
            calls.append("admitted")
            return result
        def scheduled(**kwargs):
            calls.append("scheduled")
            pending.append(kwargs)
            return types.SimpleNamespace(start=lambda: None)
        with mock.patch.object(bot._link_service, "handle", side_effect=admitted), \
                mock.patch.object(feishu_codex_bot.threading, "Thread", side_effect=scheduled), \
                mock.patch("tools.codex_assets.feishu_engineering_agent.publication.ContextPublication") as factory:
            bot._run_link_message(event, result.topic, frozenset(("codex",)))
            self.assertEqual(["admitted", "scheduled"], calls)
            factory.assert_not_called()
            bot._run_link_message(event, result.topic, frozenset(("codex",)))
            self.assertEqual(1, len(pending))
            self.assertIn("繁忙", bot.transport.send_text.call_args.args[1])
            factory.return_value.publish.side_effect = OSError("fixture")
            pending[0]["target"](*pending[0]["args"])
            self.assertTrue(bot._control_slots.acquire(blocking=False))
            bot._control_slots.release()
            bot.runner.run.assert_not_called()
            self.assertTrue(bot.jobs.empty())
        with mock.patch.object(bot._link_service, "handle", return_value=result), \
                mock.patch.object(feishu_codex_bot.threading, "Thread") as thread:
            thread.return_value.start.side_effect = RuntimeError("fixture")
            bot._run_link_message(event, result.topic, frozenset(("codex",)))
            self.assertIn("无法启动", bot.transport.send_text.call_args.args[1])
            self.assertTrue(bot._control_slots.acquire(blocking=False))
            bot._control_slots.release()

    def agent_config(self) -> feishu_codex_bot.BotConfig:
        self.policy["agent_intake_enabled"] = True
        self.policy["agent_codex_home"] = str(self.agent_home)
        for repository in self.policy["repositories"].values():
            repository["agent_allowed_modes"] = list(repository["allowed_modes"])
        self.write_policy()
        self.values.update({
            "FEISHU_AGENT_BILLING_SOURCE": "external_gateway",
            "FEISHU_AGENT_OPENAI_API_KEY": self.agent_key,
            "FEISHU_AGENT_OPENAI_BASE_URL": "https://gateway.example/v1",
            "FEISHU_AGENT_BUDGET_BACKEND": "litellm",
            "FEISHU_AGENT_BUDGET_MAX_USD": "10",
            "FEISHU_AGENT_BUDGET_KEY_ALIAS": "fixture-agent",
            "FEISHU_AGENT_MODEL": "fixture-model",
        })
        return self.config()

    def queued_agent(self, key: str, task: str = "检查测试", mode: str = "review"):
        config = self.agent_config()
        intake = AgentTaskIntake(config)
        record = intake.submit_task("codex", mode, task, key)
        bot = feishu_codex_bot.FeishuCodexBot(config, mock.Mock(), mock.Mock(), intake.store)
        job = bot._decode_job(intake.spool.get(record["id"]), intake.store.queued_task(record["id"]))
        return config, intake.store, bot, job

    @contextlib.contextmanager
    def sandboxed_git_checks(self, config):
        """Real fixture Git checks behind a mocked sandbox process transport."""
        original_run = subprocess.run
        calls = []
        def run(arguments, **kwargs):
            if arguments[0] != config.isolation_bin:
                return original_run(arguments, **kwargs)
            calls.append(arguments)
            self.assertIn("--unshare-net", arguments)
            self.assertIn("--unshare-pid", arguments)
            self.assertLess(arguments.index("--tmpfs"), arguments.index("--bind"))
            inner = arguments[arguments.index("--") + 1:]
            self.assertEqual(["rtk", "proxy", "git", "diff", "--check"], inner)
            environment = dict(kwargs["env"])
            self.assertEqual("/tmp/feishu-verification-home", environment["HOME"])
            self.assertNotIn("OPENAI_API_KEY", environment)
            # This test substitutes only bwrap transport, then runs the real
            # fixed Git command against a disposable, synthetic repository.
            test_home = self.tmp / "fixture-verification-home"
            test_home.mkdir(exist_ok=True)
            environment.update(HOME=str(test_home), XDG_DATA_HOME=str(test_home),
                               XDG_CONFIG_HOME=str(test_home), XDG_CACHE_HOME=str(test_home))
            return original_run(inner, **dict(kwargs, env=environment))
        with mock.patch.object(feishu_codex_bot.subprocess, "run", side_effect=run):
            yield calls
        self.assertTrue(calls)

    def event(
        self,
        message_id: str = "om_1",
        chat_id: str = "oc_target",
        open_id: str = "ou_owner",
        text: str = "@_user_1 检查测试",
    ) -> object:
        message = types.SimpleNamespace(
            message_id=message_id,
            chat_id=chat_id,
            message_type="text",
            content=json.dumps({"text": text}, ensure_ascii=False),
            mentions=[types.SimpleNamespace(key="_user_1")],
        )
        sender = types.SimpleNamespace(sender_id=types.SimpleNamespace(open_id=open_id))
        return types.SimpleNamespace(event=types.SimpleNamespace(message=message, sender=sender))

    def env_args(self, action: str) -> argparse.Namespace:
        env_path = self.tmp / "bot.env"
        env_path.write_text("\n".join(f"{key}={value}" for key, value in self.values.items()), encoding="utf-8")
        env_path.chmod(0o600)
        return argparse.Namespace(
            root=str(self.tmp),
            action=action,
            env_file=str(env_path),
            prompt="",
            repo="",
            mode="explain",
            confirm_send=False,
        )

    def test_private_config_files_are_required(self) -> None:
        path = self.tmp / "unsafe.env"
        path.write_text("FEISHU_APP_ID=cli_test\n", encoding="utf-8")
        path.chmod(0o644)
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "600"):
            feishu_codex_bot.load_env_file(path)
        self.policy_path.chmod(0o644)
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "600"):
            feishu_codex_bot.BotConfig.from_values(self.values, self.tmp)

    def test_repository_alias_and_layered_allowlist_are_configurable(self) -> None:
        other = self.tmp / "other"
        other.mkdir()
        (other / ".git").mkdir()
        self.policy["repositories"]["other"] = {
            "path": str(other),
            "allowed_modes": ["review"],
            "allowed_open_ids": ["ou_owner"],
        }
        self.write_policy()
        config = self.config()
        self.assertEqual(other, config.repository("other").path)
        self.assertTrue(config.sender_allowed("ou_owner", config.repository("other")))
        self.assertFalse(config.sender_allowed("ou_other", config.repository("other")))
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "未知仓库别名"):
            config.repository("missing")

    def test_runtime_rejects_repository_without_any_allowlist(self) -> None:
        self.policy["allowed_open_ids"] = []
        self.write_policy()
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "没有用户白名单"):
            self.config().validate_runtime()

    def test_retired_upload_policy_is_rejected(self):
        self.policy["repositories"]["codex"]["artifact_upload"] = {"enabled": True}
        self.write_policy()
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "artifact_upload"):
            self.config()
        self.assertTrue(hasattr(feishu_codex_bot.FeishuTransport, "send_file"))
        # Explicit scoped file retrieval is not the retired automatic artifact uploader.

    def test_real_ingress_binds_file_to_paid_task_and_readonly_mount(self):
        import io
        from tools.codex_assets.feishu_engineering_agent.attachments import AttachmentStore
        self.policy.update(engineering_enabled=True, rate_limit_count=10)
        cfg = self.agent_config()
        store = feishu_codex_bot.StateStore(cfg.state_db)
        transport, runner = mock.Mock(), mock.Mock()
        bot = feishu_codex_bot.FeishuCodexBot(cfg, transport, runner, store)
        data = b"fixture robot log\n"
        transport.open_resource.side_effect = lambda *_: contextlib.nullcontext(io.BytesIO(data))
        attachment = self.event(message_id="om_file")
        attachment.header = types.SimpleNamespace(tenant_key="tenant")
        attachment.event.message.message_type = "file"
        attachment.event.message.chat_type = "p2p"
        attachment.event.message.content = json.dumps({"file_key":"fixture_key","file_name":"robot.log"})
        task = self.event(message_id="om_task", text="分析刚才的日志")
        task.header = attachment.header
        task.event.message.chat_type = "p2p"
        task.event.message.root_id = "om_file"
        with mock.patch.object(feishu_codex_bot.threading, "Thread", side_effect=lambda **kwargs:
                types.SimpleNamespace(start=lambda: kwargs["target"](*kwargs["args"]))):
            bot.on_message(attachment)
            self.assertEqual([], store.pending())
            transport.open_resource.assert_called_once()
            runner.run.assert_not_called()
            bot.on_message(task)
        queued = store.pending()
        self.assertEqual(len(queued), 1)
        task_id = queued[0]["id"]
        job = bot._decode_job(bot.spool.get(task_id), store.queued_task(task_id))
        self.assertIn(hashlib.sha256(data).hexdigest(), job.task)
        self.assertIn("/tmp/feishu-inputs/", job.task)
        mounts = AttachmentStore(store).task_mounts(task_id, "codex")
        self.assertEqual(len(mounts), 1)
        source, target = mounts[0]
        self.assertEqual(source.read_bytes(), data)
        command = feishu_codex_bot.sandbox_command(cfg, cfg.workdir, ["codex", "--version"],
                     dedicated=True, writable_workdir=False, attachment_mounts=mounts)
        self.assertIn(["--ro-bind", str(source), target],
                      [command[i:i+3] for i in range(len(command)-2)])
        self.assertIn(["--tmpfs", str(source.parent)],
                      [command[i:i+2] for i in range(len(command)-1)])
        source.write_bytes(b"x" * len(data))
        with mock.patch.object(feishu_codex_bot.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "附件失效"):
                feishu_codex_bot.CodexRunner(cfg).run(job)
        popen.assert_not_called()

    def test_recall_event_uses_exact_chat_tenant_and_cancels_queued_file_task(self):
        import io
        self.policy.update(engineering_enabled=True,rate_limit_count=10)
        cfg=self.agent_config()
        store=feishu_codex_bot.StateStore(cfg.state_db)
        transport,runner=mock.Mock(),mock.Mock()
        bot=feishu_codex_bot.FeishuCodexBot(cfg,transport,runner,store)
        transport.open_resource.side_effect=lambda *_:contextlib.nullcontext(io.BytesIO(b"fixture log"))
        attachment=self.event(message_id="om_recall_file")
        attachment.header=types.SimpleNamespace(tenant_key="tenant")
        attachment.event.message.message_type="file"
        attachment.event.message.chat_type="p2p"
        attachment.event.message.content=json.dumps({"file_key":"fixture","file_name":"robot.log"})
        task=self.event(message_id="om_recall_task",text="分析日志异常")
        task.header=attachment.header
        task.event.message.chat_type="p2p"
        task.event.message.root_id="om_recall_file"
        with mock.patch.object(feishu_codex_bot.threading,"Thread",side_effect=lambda **kwargs:
                types.SimpleNamespace(start=lambda:kwargs["target"](*kwargs["args"]))):
            bot.on_message(attachment)
            bot.on_message(task)
        task_id=store.pending()[0]["id"]
        recall=types.SimpleNamespace(header=types.SimpleNamespace(tenant_key="tenant"),
                                     event=types.SimpleNamespace(chat_id="oc_other",message_id="om_recall_file"))
        bot.on_recalled(recall)
        self.assertEqual("queued",store.task_status(task_id))
        recall.event.chat_id=cfg.target_chat_id
        recall.header.tenant_key="different-tenant"
        bot.on_recalled(recall)
        self.assertEqual("queued",store.task_status(task_id))
        recall.header.tenant_key="tenant"
        bot.on_recalled(recall)
        self.assertEqual("canceled",store.task_status(task_id))
        runner.run.assert_not_called()
        self.assertNotIn(task_id,bot.spool.ids())
        with mock.patch.object(feishu_codex_bot.threading,"Thread",side_effect=lambda **kwargs:
                types.SimpleNamespace(start=lambda:kwargs["target"](*kwargs["args"]))):
            bot.on_message(attachment)
        transport.open_resource.assert_called_once()

    def test_local_mcp_replies_are_not_broadcast_to_group(self):
        config, store, bot, job = self.queued_agent("private-reply-1")
        bot._send_safe(job.chat_id, "private task", job.message_id)
        bot._send_chunks(job.chat_id, "private result", job.message_id)
        bot.transport.send_text.assert_not_called()
        with store._connect() as db:
            remote = insert_legacy_task(db, "om_remote", f"agent:{os.getuid()}", "codex", "review")
        self.assertIsNone(store.agent_task_detail(remote, f"agent:{os.getuid()}"))
        self.assertEqual("missing",store.request_agent_cancel(remote,f"agent:{os.getuid()}",local_only=True))
        self.assertEqual("queued", store.task_status(remote))

    def test_worktree_strategy_requires_isolated_root(self) -> None:
        self.policy["repositories"]["codex"].update(
            {"allowed_modes": ["edit"], "edit_strategy": "worktree"}
        )
        self.write_policy()
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "worktree_root"):
            self.config()

    def test_in_place_strategy_rejects_automatic_commit(self) -> None:
        self.policy["repositories"]["codex"].update(
            {
                "allowed_modes": ["edit"],
                "edit_strategy": "in_place",
                "commit_enabled": True,
            }
        )
        self.write_policy()
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "隔离 worktree"):
            self.config()

    def test_edit_strategy_summary_reports_only_editable_repositories(self) -> None:
        self.policy["repositories"]["codex"].update({"allowed_modes": ["edit"], "worktree_root": str(self.tmp.parent / (self.tmp.name + "-worktrees"))})
        self.write_policy()
        self.assertEqual("worktree:1", feishu_codex_bot.edit_strategy_summary(self.config()))

    def test_feishu_task_dedupe_and_task_identity_are_atomic(self) -> None:
        config, store, bot, job = self.queued_agent("atomic-request-1")
        with store._connect() as conn:
            tasks = conn.execute(
                "SELECT id,status FROM tasks WHERE message_id=?", (job.message_id,)
            ).fetchall()
            sources = conn.execute(
                "SELECT kind,value FROM task_sources WHERE task_id=?", (job.task_id,)
            ).fetchall()
        self.assertEqual(1, len(tasks))
        self.assertEqual("queued", tasks[0]["status"])
        self.assertEqual({"agent-request-sha256", "agent-policy-sha256"},
                         {row["kind"] for row in sources})
        self.assertEqual(job.task, bot.spool.get(job.task_id)["task"])
        repeated = AgentTaskIntake(config).submit_task("codex", "review", "检查测试", "atomic-request-1")
        self.assertEqual(job.task_id, repeated["id"])
        self.assertFalse(repeated["created"])
        with store._connect() as conn:
            self.assertEqual(1, conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE message_id=?", (job.message_id,)
            ).fetchone()[0])

    def test_state_store_tracks_status_and_cancels_queued_tasks(self) -> None:
        _config, store, _bot, job = self.queued_agent("state-cancel-1")
        task_id = job.task_id
        self.assertEqual("queued", store.task_status(task_id))
        self.assertEqual("canceled",store.request_agent_cancel(task_id,f"agent:{os.getuid()}",local_only=True))
        self.assertEqual("canceled", store.task_status(task_id))

    def test_state_store_creates_private_db_and_refuses_unsafe_existing_state(self) -> None:
        config, store, _bot, job = self.queued_agent("private-state-1")
        self.assertEqual(0o600, config.state_db.stat().st_mode & 0o777)
        config.state_db.chmod(0o644)
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "0600"):
            feishu_codex_bot.StateStore(config.state_db)
        self.assertEqual(0o644, config.state_db.stat().st_mode & 0o777)
        config.state_db.chmod(0o600)
        link = self.tmp / "linked.sqlite3"
        link.symlink_to(config.state_db)
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "0600"):
            feishu_codex_bot.StateStore(link)
        self.assertEqual("queued", feishu_codex_bot.StateStore(config.state_db).task_status(job.task_id))

    def test_state_store_closes_connections_after_commit_and_rollback(self) -> None:
        store = feishu_codex_bot.StateStore(self.config().state_db)
        with store._connect() as connection:
            connection.execute("CREATE TABLE fixture_transactions (value TEXT PRIMARY KEY)")
        insert = "INSERT INTO fixture_transactions VALUES (?)"
        with store._connect() as committed:
            committed.execute(insert, ("committed",))
        with self.assertRaises(sqlite3.ProgrammingError):
            committed.execute("SELECT 1")

        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with store._connect() as rolled_back:
                rolled_back.execute(insert, ("rolled-back",))
                raise RuntimeError("rollback")
        with self.assertRaises(sqlite3.ProgrammingError):
            rolled_back.execute("SELECT 1")

        with store._connect() as connection:
            rows = connection.execute("SELECT value FROM fixture_transactions").fetchall()
        self.assertEqual(["committed"], [row[0] for row in rows])

    def test_rate_limiter_is_per_sender_and_windowed(self) -> None:
        limiter = feishu_codex_bot.RateLimiter(2, 60)
        self.assertTrue(limiter.allow("ou_owner", now=0))
        self.assertTrue(limiter.allow("ou_owner", now=1))
        self.assertFalse(limiter.allow("ou_owner", now=2))
        self.assertTrue(limiter.allow("ou_other", now=2))
        self.assertTrue(limiter.allow("ou_owner", now=61))

    def test_outer_sandbox_uses_private_pid_namespace_and_procfs(self) -> None:
        config = self.agent_config()
        runner = feishu_codex_bot.CodexRunner(config)
        args = ["exec", "--sandbox", "read-only", "-C", str(config.workdir), "fixture"]
        cmd = runner._isolated_command(config.workdir, args, dedicated=True, writable_workdir=False)
        root = cmd.index("--ro-bind")
        proc = cmd.index("--proc")
        sep = cmd.index("--")
        self.assertIn("--unshare-pid", cmd[:root])
        self.assertNotIn(["/", "/"], [cmd[i+1:i+3] for i,x in enumerate(cmd) if x=="--ro-bind"])
        self.assertIn([str(config.workdir),str(config.workdir)],
                      [cmd[i+1:i+3] for i,x in enumerate(cmd) if x=="--ro-bind"])
        self.assertGreater(proc, root + 2)
        self.assertEqual("/proc", cmd[proc + 1])
        self.assertLess(proc, sep)
        self.assertIn("--die-with-parent", cmd[:sep])
        self.assertIn("--new-session", cmd[:sep])
        for index, arg in enumerate(cmd[:sep]):
            if arg in ("--bind", "--ro-bind", "--dev-bind"):
                self.assertNotEqual("/proc", cmd[index + 1])
                self.assertNotEqual("/proc", cmd[index + 2])
        for denied in config.deny_read_paths:
            self.assertTrue(any(
                cmd[i:i + 2] == ["--tmpfs", str(denied)]
                for i in range(proc + 2, sep)
            ))
        self.assertEqual([config.codex_bin, *args], cmd[sep + 1:])
        writable = [cmd[i + 1:i + 3] for i, value in enumerate(cmd[:sep]) if value == "--bind"]
        self.assertEqual([[str(self.agent_home), str(self.agent_home)]], writable)
        self.assertIn([str(self.tmp / ".git"), str(self.tmp / ".git")],
                      [cmd[i + 1:i + 3] for i, value in enumerate(cmd[:sep]) if value == "--ro-bind"])

    def test_sandbox_refuses_broad_toolchain_mounts_and_other_repository_paths(self) -> None:
        config=self.agent_config()
        for path in (pathlib.Path("/"),self.tmp,self.tmp.parent,pathlib.Path.home()):
            changed=dataclasses.replace(config,sandbox_read_paths=(path,))
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError,"sandbox_read_paths"):
                feishu_codex_bot.sandbox_command(changed,config.workdir,["git","status"],verification=True)
        other=self.tmp/"unregistered"
        other.mkdir()
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError,"唯一授权"):
            feishu_codex_bot.sandbox_command(config,other,["git","status"],verification=True)

    def test_verification_is_offline_and_cannot_read_execution_credentials(self) -> None:
        config = self.agent_config()
        repository = dataclasses.replace(config.repository("codex"), commit_enabled=False,
                                         verification_commands=(("python", "-m", "pytest"),))
        manager = feishu_codex_bot.WorktreeManager(config)
        with tempfile.TemporaryDirectory(prefix="verification-personal-") as directory:
            personal = pathlib.Path(directory)
            for relative in (".codex", ".ssh", ".aws", ".config/gh", ".config/gcloud", ".kube", ".gnupg"):
                (personal / relative).mkdir(parents=True)
            (personal / ".git-credentials").write_text("synthetic-credential")
            (personal / ".netrc").write_text("synthetic-credential")
            unsafe_environment = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(personal),
                "CODEX_HOME": str(personal / ".codex"), "OPENAI_API_KEY": "must-not-pass",
                "FEISHU_APP_SECRET": "must-not-pass", "FEISHU_AGENT_OPENAI_API_KEY": "must-not-pass",
                "CODEX_API_KEY": "must-not-pass", "HTTP_PROXY": "must-not-pass",
                "HTTPS_PROXY": "must-not-pass", "SSH_AUTH_SOCK": "must-not-pass",
                "PYTHONPATH": "must-not-pass",
            }
            with mock.patch.object(pathlib.Path, "home", return_value=personal), \
                    mock.patch.dict(os.environ, unsafe_environment, clear=True), \
                    mock.patch.object(manager, "snapshot", return_value="after"), \
                    mock.patch.object(feishu_codex_bot.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)) as run:
                self.assertEqual("", manager.verify_and_commit(self.tmp, repository, 1, "before"))
            run.assert_called_once()
            arguments = run.call_args.args[0]
            environment = run.call_args.kwargs["env"]
            self.assertEqual(config.isolation_bin, arguments[0])
            self.assertIn("--unshare-net", arguments)
            self.assertEqual(["rtk", "proxy", "python", "-m", "pytest"], arguments[arguments.index("--") + 1:])
            binds = [arguments[i + 1:i + 3] for i, value in enumerate(arguments) if value == "--bind"]
            self.assertEqual([[str(self.tmp), str(self.tmp)]], binds)
            masks = [arguments[i + 1] for i, value in enumerate(arguments) if value == "--tmpfs"]
            for path in (config.agent_codex_home, personal / ".codex", personal / ".ssh", personal / ".aws",
                         personal / ".config/gh", personal / ".config/gcloud", personal / ".kube", personal / ".gnupg"):
                self.assertIn(str(path), masks)
            self.assertIn("/run", masks)
            readonly = [arguments[i + 1:i + 3] for i, value in enumerate(arguments) if value == "--ro-bind"]
            self.assertIn(["/dev/null", str(personal / ".netrc")], readonly)
            self.assertIn(["/dev/null", str(personal / ".git-credentials")], readonly)
            self.assertIn([str(self.tmp / ".git"), str(self.tmp / ".git")], readonly)
            self.assertNotIn("must-not-pass", environment.values())
            self.assertNotIn("CODEX_HOME", environment)
            self.assertEqual("/tmp/feishu-verification-home", environment["HOME"])
            self.assertEqual("1", environment["GIT_CONFIG_NOSYSTEM"])
            self.assertEqual("/dev/null", environment["GIT_CONFIG_GLOBAL"])

    def test_verification_sandbox_failure_never_falls_back_to_host_or_commits(self) -> None:
        config = self.config()
        manager = feishu_codex_bot.WorktreeManager(config)
        for outcome in (OSError("sandbox unavailable"), types.SimpleNamespace(returncode=1)):
            with self.subTest(outcome=type(outcome).__name__), \
                    mock.patch.object(manager, "snapshot", return_value="after"), \
                    mock.patch.object(manager, "_git") as git, \
                    mock.patch.object(feishu_codex_bot.subprocess, "run") as run:
                if isinstance(outcome, Exception):
                    run.side_effect = outcome
                else:
                    run.return_value = outcome
                with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "验证"):
                    manager.verify_and_commit(self.tmp, config.repository("codex"), 1, "before")
                run.assert_called_once()
                self.assertEqual(config.isolation_bin, run.call_args.args[0][0])
                git.assert_not_called()

    def test_codex_runner_is_read_only_fixed_to_alias_and_strips_secrets(self) -> None:
        runner = feishu_codex_bot.CodexRunner(self.agent_config())
        job = feishu_codex_bot.BotJob(
            1,
            "om_1",
            "oc_target",
            f"agent:{os.getuid()}",
            "task",
            "codex",
            "review",
            "检查仓库",
        )
        with mock.patch.dict(
            feishu_codex_bot.os.environ,
            {"FEISHU_APP_SECRET": "must-not-leak", "CODEX_API_KEY": "personal-must-not-leak",
             "OPENAI_API_KEY": "personal-api-must-not-leak"},
            clear=True,
        ), native_process_fixture(self) as (popen, processes):
            self.assertEqual("完成", runner.run(job).text)
        self.assertEqual(0, processes[0].returncode)
        command = popen.call_args.args[0]
        child_env = popen.call_args.kwargs["env"]
        self.assertIn("app-server", command)
        self.assertIn('approval_policy="on-request"', command)
        self.assertIn("--tmpfs", command)
        self.assertIn(str(self.tmp / "mcp/secrets"), command)
        self.assertIn("--chdir", command)
        self.assertIn(str(self.tmp), command)
        self.assertNotIn("FEISHU_APP_SECRET", child_env)
        self.assertNotIn("CODEX_API_KEY", child_env)
        self.assertEqual(self.agent_key, child_env["OPENAI_API_KEY"])
        self.assertEqual(str(self.agent_home), child_env["HOME"])
        self.assertEqual(str(self.agent_home), child_env["CODEX_HOME"])
        self.assertEqual("core.hooksPath", child_env["GIT_CONFIG_KEY_0"])
        self.assertEqual("never", child_env["GIT_CONFIG_VALUE_1"])

    def test_remote_native_question_through_authenticated_feishu_ingress(self):
        from concurrent.futures import ThreadPoolExecutor
        from tools.codex_assets.feishu_engineering_agent.models import InboundEvent, IntakeRejected
        self.policy.update(engineering_enabled=True, rate_limit_count=10)
        cfg = self.agent_config()
        store = feishu_codex_bot.StateStore(cfg.state_db)
        transport = mock.Mock()
        runner = feishu_codex_bot.CodexRunner(cfg)
        bot = feishu_codex_bot.FeishuCodexBot(cfg,transport,runner,store)
        task = self.event(message_id="om_native_task",text="分析日志异常")
        task.header = types.SimpleNamespace(tenant_key="tenant")
        task.event.message.chat_type = "p2p"
        bot.on_message(task)
        task_id = store.pending()[0]["id"]
        job = bot._decode_job(bot.spool.get(task_id),store.queued_task(task_id))
        self.assertTrue(store.claim_queued(task_id))
        with native_process_fixture(self, case="question") as (_, processes):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(runner.run,job,"",persistent_session=True)
                deadline = time.monotonic() + 8
                identity = ""
                while time.monotonic() < deadline:
                    with store._connect() as db:
                        row = db.execute("SELECT interaction_id,status FROM engineering_native_interactions WHERE task_id=?",
                                         (task_id,)).fetchone()
                    if row is not None and row["status"] == "pending":
                        identity = row["interaction_id"]
                        break
                    if future.done():
                        future.result()
                    time.sleep(.02)
                self.assertTrue(identity)
                with store._connect() as db:
                    active = db.execute("SELECT thread_id,turn_id,status FROM engineering_native_turns WHERE task_id=?",(task_id,)).fetchone()
                    self.assertEqual("intent",active["status"])
                    self.assertEqual("018f0000-0000-7000-8000-000000000012",active["turn_id"])
                observer = InboundEvent("feishu_message","tenant",cfg.target_chat_id,"ou_owner","om_sessions","/sessions")
                listing = bot._native_interactions.sessions(observer,frozenset({"codex"}))
                self.assertIn("#"+str(task_id),listing)
                self.assertIn("待确认=1",listing)
                self.assertIn("root:om_native_task",listing)
                wrong = InboundEvent("feishu_message","tenant",cfg.target_chat_id,
                                     "ou_other","om_wrong",'/answer '+identity+' {"route":"A"}')
                self.assertNotIn("#"+str(task_id),bot._native_interactions.sessions(wrong,frozenset({"codex"})))
                self.assertNotIn("#"+str(task_id),bot._native_interactions.sessions(observer,frozenset({"other"})))
                with self.assertRaises(IntakeRejected):
                    bot._native_interactions.respond(wrong,"root:om_native_task",frozenset({"codex"}),
                                                     identity,"answer",'{"route":"A"}')
                answer = self.event(message_id="om_native_answer",text='/answer '+identity+' {"route":"A"}')
                answer.header = task.header
                answer.event.message.chat_type = "p2p"
                answer.event.message.root_id = "om_native_task"
                bot.on_message(answer)
                result = future.result(timeout=15)
                self.assertEqual("完成",result.text)
                self.assertEqual("018f0000-0000-7000-8000-000000000011",result.thread_id)
        self.assertEqual(0,processes[0].returncode)
        with store._connect() as db:
            row = db.execute("SELECT status,decision_sha256 FROM engineering_native_interactions WHERE interaction_id=?",
                             (identity,)).fetchone()
            self.assertEqual("resolved",row["status"])
            self.assertEqual(64,len(row["decision_sha256"]))
            self.assertEqual("completed",db.execute("SELECT status FROM engineering_native_turns WHERE task_id=?",
                                                    (task_id,)).fetchone()[0])

    def test_scoped_permission_confirmed_by_exact_feishu_owner(self):
        from concurrent.futures import ThreadPoolExecutor
        from tools.codex_assets.feishu_engineering_agent.models import InboundEvent,IntakeRejected
        self.policy.update(engineering_enabled=True,rate_limit_count=10)
        cfg=self.agent_config()
        target=self.tmp/"permission.log"
        target.write_text("fixture")
        target.chmod(0o600)
        store=feishu_codex_bot.StateStore(cfg.state_db)
        transport=mock.Mock()
        runner=feishu_codex_bot.CodexRunner(cfg)
        bot=feishu_codex_bot.FeishuCodexBot(cfg,transport,runner,store)
        task=self.event(message_id="om_scoped_permission",text="分析日志")
        task.header=types.SimpleNamespace(tenant_key="tenant")
        task.event.message.chat_type="p2p"
        bot.on_message(task)
        task_id=store.pending()[0]["id"]
        job=bot._decode_job(bot.spool.get(task_id),store.queued_task(task_id))
        self.assertTrue(store.claim_queued(task_id))
        with native_process_fixture(self,case="permission") as (popen,processes):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future=pool.submit(runner.run,job,"",persistent_session=True)
                deadline=time.monotonic()+8
                identity=""
                while time.monotonic()<deadline:
                    with store._connect() as db:
                        row=db.execute("SELECT interaction_id,status FROM engineering_native_interactions WHERE task_id=?",(task_id,)).fetchone()
                    if row is not None and row["status"]=="pending":
                        identity=row["interaction_id"]
                        break
                    if future.done():
                        future.result()
                    time.sleep(.02)
                self.assertTrue(identity)
                text="/approve "+identity
                owner=InboundEvent("feishu_message","tenant",cfg.target_chat_id,"ou_owner","om_grant",text)
                other=InboundEvent("feishu_message","tenant",cfg.target_chat_id,"ou_other","om_wrong",text)
                allowed=frozenset({"codex"})
                topic="root:om_scoped_permission"
                listing=bot._native_interactions.pending(owner,topic,allowed)
                self.assertIn("read permission.log",listing)
                self.assertIn(text,listing)
                self.assertNotIn(str(self.tmp),listing)
                with self.assertRaises(IntakeRejected):
                    bot._native_interactions.respond(other,topic,allowed,identity,"approve","")
                answer=self.event(message_id="om_grant",text=text)
                answer.header=task.header
                answer.event.message.chat_type="p2p"
                answer.event.message.root_id="om_scoped_permission"
                bot.on_message(answer)
                self.assertEqual("完成",future.result(timeout=15).text)
        self.assertEqual(0,processes[0].returncode)
        self.assertIn("features.request_permissions_tool=true",popen.call_args.args[0])
        with store._connect() as db:
            row=db.execute("SELECT status,decision_sha256 FROM engineering_native_interactions WHERE interaction_id=?",(identity,)).fetchone()
            self.assertEqual("resolved",row["status"])
            self.assertEqual(64,len(row["decision_sha256"]))
        with self.assertRaises(IntakeRejected):
            bot._native_interactions.respond(owner,topic,allowed,identity,"approve","")

    def test_explicit_local_handoff_uses_completed_native_receipt_and_one_use_code(self):
        import io
        from tools.codex_assets.feishu_engineering_agent.handoff import issue,redeem
        from tools.codex_assets.feishu_engineering_agent.models import InboundEvent,IntakeRejected
        self.policy.update(engineering_enabled=True,rate_limit_count=10)
        cfg=self.agent_config()
        store=feishu_codex_bot.StateStore(cfg.state_db)
        transport=mock.Mock()
        runner=feishu_codex_bot.CodexRunner(cfg)
        bot=feishu_codex_bot.FeishuCodexBot(cfg,transport,runner,store)
        task=self.event(message_id="om_handoff_task",text="分析启动异常")
        task.header=types.SimpleNamespace(tenant_key="tenant")
        task.event.message.chat_type="p2p"
        bot.on_message(task)
        task_id=store.pending()[0]["id"]
        job=bot._decode_job(bot.spool.get(task_id),store.queued_task(task_id))
        self.assertTrue(store.claim_queued(task_id))
        with native_process_fixture(self,answer="fixture result "+cfg.agent_openai_api_key):
            result=runner.run(job,"",persistent_session=True)
        bot._engineering_executor.finish(job,result,None)
        store.complete_with_output(task_id,result.text)
        scope=frozenset({"codex"})
        text="/handoff "+str(task_id)
        topic="root:om_handoff_task"
        event=InboundEvent("feishu_message","tenant",cfg.target_chat_id,"ou_owner","om_handoff",text)
        other=InboundEvent("feishu_message","tenant",cfg.target_chat_id,"ou_other","om_other_handoff",text)
        for candidate,selected,direct in ((other,topic,True),(event,"root:other",True),(event,topic,False)):
            with self.assertRaises(IntakeRejected):
                issue(cfg,store,candidate,selected,scope,task_id,direct=direct)
        message=self.event(message_id="om_handoff",text=text)
        message.header=task.header
        message.event.message.chat_type="p2p"
        message.event.message.root_id="om_handoff_task"
        transport.send_text.reset_mock()
        with mock.patch.object(feishu_codex_bot.threading,"Thread",side_effect=lambda **kwargs:
                types.SimpleNamespace(start=lambda:kwargs["target"](*kwargs["args"]))):
            bot.on_message(message)
        reply="".join(call.args[1] for call in transport.send_text.call_args_list)
        code=reply.split("：",1)[1].splitlines()[0]
        self.assertRegex(code,r"^[a-f0-9]{32}$")
        with store._connect() as db:
            self.assertEqual(hashlib.sha256(code.encode()).hexdigest(),db.execute(
                "SELECT code_sha256 FROM engineering_local_handoffs").fetchone()[0])
            self.assertNotIn(code,"\n".join(db.iterdump()))
        with self.assertRaises(IntakeRejected):
            issue(cfg,store,event,topic,scope,task_id,direct=True)
        output=io.StringIO()
        with mock.patch.object(feishu_codex_bot.BotConfig,"from_values",return_value=cfg), \
                mock.patch("sys.stdin.isatty",return_value=True), \
                mock.patch("getpass.getpass",return_value=code), \
                mock.patch.object(feishu_codex_bot,"CodexRunner") as new_runner, \
                mock.patch.object(feishu_codex_bot,"FeishuTransport") as new_transport, \
                contextlib.redirect_stdout(output):
            self.assertEqual(0,feishu_codex_bot.run(self.env_args("redeem-handoff")))
        new_runner.assert_not_called()
        new_transport.assert_not_called()
        snapshot=json.loads(output.getvalue())
        self.assertEqual(task_id,snapshot["task_id"])
        self.assertEqual("codex",snapshot["repository"])
        self.assertFalse(snapshot["native_thread_adopted"])
        self.assertFalse(snapshot["model_invoked"])
        self.assertFalse(snapshot["managed_worktree_edit_allowed"])
        self.assertNotIn(cfg.agent_openai_api_key,output.getvalue())
        self.assertIn("[redacted]",snapshot["result"])
        with self.assertRaises(IntakeRejected):
            redeem(cfg,store,code)
        # A newer authorization revokes the previous unconsumed code.
        def grant(mid):
            ev=InboundEvent("feishu_message","tenant",cfg.target_chat_id,"ou_owner",mid,text)
            return issue(cfg,store,ev,topic,scope,task_id,direct=True)
        stale=grant("om_grant_1")
        current=grant("om_grant_2")
        with self.assertRaises(IntakeRejected):
            redeem(cfg,store,stale)
        with store._connect() as db:
            db.execute("UPDATE engineering_local_handoffs SET expires_at=0 WHERE code_sha256=?",
                       (hashlib.sha256(current.encode()).hexdigest(),))
        with self.assertRaises(IntakeRejected):
            redeem(cfg,store,current)
        changed=grant("om_grant_3")
        with store._connect() as db:
            db.execute("UPDATE engineering_task_outputs SET body='changed' WHERE task_id=?",(task_id,))
        with self.assertRaises(IntakeRejected):
            redeem(cfg,store,changed)

    def test_worker_completion_outbox_recovers_same_uuid_without_model_replay(self):
        self.policy.update(engineering_enabled=True,rate_limit_count=10)
        cfg=dataclasses.replace(self.agent_config(),reply_chunk_chars=500)
        store=feishu_codex_bot.StateStore(cfg.state_db)
        transport=mock.Mock()
        transport.resolve_sources.return_value=""
        runner=feishu_codex_bot.CodexRunner(cfg)
        bot=feishu_codex_bot.FeishuCodexBot(cfg,transport,runner,store)
        task=self.event(message_id="om_outbox_task",text="分析启动异常")
        task.header=types.SimpleNamespace(tenant_key="tenant")
        task.event.message.chat_type="p2p"
        bot.on_message(task)
        bot.refill_pending()
        job=bot.jobs.get_nowait()
        with native_process_fixture(self,answer="r"*1200) as (popen,processes), \
                mock.patch.object(bot.jobs,"get",side_effect=[job,SystemExit]), \
                mock.patch.object(bot.jobs,"task_done"):
            with self.assertRaises(SystemExit):
                bot.worker()
        self.assertEqual("completed",store.task_status(job.task_id))
        self.assertEqual(1,popen.call_count)
        transport.send_result_chunk.assert_not_called()
        with store._connect() as db:
            rows=list(db.execute("SELECT * FROM engineering_result_outbox ORDER BY sequence"))
        self.assertEqual(3,len(rows))
        self.assertTrue(all(x["status"]=="pending" and x["attempts"]==0 for x in rows))
        ids=[x["reply_uuid"] for x in rows]
        transport.send_result_chunk.side_effect=[OSError("fixture connection"),"om_reply_1","om_reply_2","om_reply_3"]
        self.assertTrue(bot._result_outbox.dispatch_once())
        with store._connect() as db:
            first=db.execute("SELECT * FROM engineering_result_outbox WHERE sequence=0").fetchone()
            self.assertEqual("pending",first["status"])
            self.assertEqual(1,first["attempts"])
            self.assertEqual(ids[0],first["reply_uuid"])
            # Crash after durable claim, before any further receipt.
            db.execute("UPDATE engineering_result_outbox SET status='sending',next_attempt=0 WHERE sequence=0")
        restarted=feishu_codex_bot.FeishuCodexBot(cfg,transport,mock.Mock(),store)
        restarted.recover_pending()
        restarted._result_outbox.recover()
        self.assertTrue(restarted.jobs.empty())
        for _ in range(3):
            self.assertTrue(restarted._result_outbox.dispatch_once())
        restarted.runner.run.assert_not_called()
        calls=transport.send_result_chunk.call_args_list
        self.assertEqual([ids[0],ids[0],ids[1],ids[2]],[x.args[3] for x in calls])
        self.assertTrue(all(x.args[0]==cfg.target_chat_id and x.args[2]=="om_outbox_task" for x in calls))
        self.assertEqual(calls[0].args[1],calls[1].args[1])
        with store._connect() as db:
            rows=list(db.execute("SELECT status,body,remote_message_id FROM engineering_result_outbox ORDER BY sequence"))
            self.assertEqual(["sent"]*3,[x["status"] for x in rows])
            self.assertEqual([""]*3,[x["body"] for x in rows])
            self.assertEqual(["om_reply_1","om_reply_2","om_reply_3"],[x["remote_message_id"] for x in rows])

    def test_result_outbox_expiry_and_recall_are_fail_closed(self):
        from tools.codex_assets.feishu_engineering_agent.attachments import AttachmentStore
        self.policy.update(engineering_enabled=True,rate_limit_count=10)
        cfg=self.agent_config()
        store=feishu_codex_bot.StateStore(cfg.state_db)
        transport=mock.Mock()
        runner=feishu_codex_bot.CodexRunner(cfg)
        bot=feishu_codex_bot.FeishuCodexBot(cfg,transport,runner,store)
        for mid in ("om_expired_result","om_revoked_result","om_policy_changed_result"):
            task=self.event(message_id=mid,text="分析启动异常")
            task.header=types.SimpleNamespace(tenant_key="tenant")
            task.event.message.chat_type="p2p"
            bot.on_message(task)
            bot.refill_pending()
            job=bot.jobs.get_nowait()
            self.assertTrue(store.claim_queued(job.task_id))
            with native_process_fixture(self,answer="fixture report"):
                result=runner.run(job,"",persistent_session=True)
            bot._engineering_executor.finish(job,result,None)
            store.complete_with_output(job.task_id,result.text,notification_config=cfg)
            if mid=="om_expired_result":
                with store._connect() as db:
                    db.execute("UPDATE engineering_result_outbox SET expires_at=0 WHERE task_id=?",(job.task_id,))
            elif mid=="om_revoked_result":
                AttachmentStore(store).recall_message("tenant",cfg.target_chat_id,mid)
            else:
                with store._connect() as db:
                    db.execute("UPDATE engineering_context_tasks SET policy_sha256=? WHERE task_id=?",
                               ("b"*64,job.task_id))
            self.assertFalse(bot._result_outbox.dispatch_once())
            self.assertEqual("completed",store.task_status(job.task_id))
        transport.send_result_chunk.assert_not_called()
        with store._connect() as db:
            rows=list(db.execute("SELECT status,body FROM engineering_result_outbox ORDER BY task_id"))
            self.assertEqual(["unknown","revoked","revoked"],[x["status"] for x in rows])
            self.assertEqual(["","",""],[x["body"] for x in rows])

    def test_result_outbox_sdk_reply_uses_stable_uuid_and_exact_chat_receipt(self):
        import uuid
        from lark_oapi.api.im.v1 import ReplyMessageRequest,ReplyMessageRequestBody
        transport=object.__new__(feishu_codex_bot.FeishuTransport)
        transport.config=self.config()
        transport.ReplyMessageRequest=ReplyMessageRequest
        transport.ReplyMessageRequestBody=ReplyMessageRequestBody
        transport.client=mock.Mock()
        response=transport.client.im.v1.message.reply.return_value
        response.success.return_value=True
        response.data=types.SimpleNamespace(chat_id=transport.config.target_chat_id,message_id="om_actual_reply")
        identity=str(uuid.uuid4())
        self.assertEqual("om_actual_reply",transport.send_result_chunk(
            transport.config.target_chat_id,"fixture text","om_origin",identity))
        request=transport.client.im.v1.message.reply.call_args.args[0]
        self.assertEqual(identity,request.request_body.uuid)
        self.assertTrue(request.request_body.reply_in_thread)
        self.assertEqual({"text":"fixture text"},json.loads(request.request_body.content))
        response.data.chat_id="oc_wrong"
        with self.assertRaises(feishu_codex_bot.FeishuCodexError):
            transport.send_result_chunk(transport.config.target_chat_id,"fixture text","om_origin",identity)
        transport.client.im.v1.message.create.assert_not_called()

    def test_generated_report_and_artifacts_are_only_retrievable_after_exact_completed_task(self):
        from tools.codex_assets.feishu_engineering_agent.models import InboundEvent
        from tools.codex_assets.feishu_engineering_agent.attachments import AttachmentStore, AttachmentError, snapshot_inputs
        from tools.codex_assets.feishu_engineering_agent.artifacts import publish_artifacts,prepare_stage
        self.policy.update(engineering_enabled=True,rate_limit_count=10)
        self.policy["repositories"]["codex"].update(
            allowed_modes=["explain","review","edit"],edit_strategy="worktree",
            worktree_root=str(self.tmp.parent / (self.tmp.name+"-out-worktrees")),commit_enabled=True,
            verification_commands=[["git","diff","--check"]])
        cfg = self.agent_config()
        store = feishu_codex_bot.StateStore(cfg.state_db)
        bot = feishu_codex_bot.FeishuCodexBot(cfg,mock.Mock(),mock.Mock(),store)
        task = self.event(message_id="om_artifact_task",text="修复日志异常")
        task.header = types.SimpleNamespace(tenant_key="tenant")
        task.event.message.chat_type = "p2p"
        bot.on_message(task)
        task_id = store.pending()[0]["id"]
        self.assertTrue(store.claim_queued(task_id))
        binding = bot._engineering_executor.binding(task_id)
        stage = prepare_stage(cfg,task_id)
        (stage/"firmware.bin").write_bytes(b"fixture firmware")
        (stage/"runtime.log").write_bytes(b"fixture log")
        records = publish_artifacts(cfg,store,task_id,binding,"fixture report")
        self.assertEqual({"firmware.bin","runtime.log","task-"+str(task_id)+"-report.md"},{x["name"] for x in records})
        self.assertFalse(stage.exists())
        attachments = AttachmentStore(store)
        event = InboundEvent("feishu_message","tenant",cfg.target_chat_id,"ou_owner","om_artifact_get","/file "+records[0]["id"])
        self.assertEqual([],attachments.list_files(event,"root:om_artifact_task",frozenset({"codex"})))
        with self.assertRaises(AttachmentError):
            attachments.send(event,"root:om_artifact_task",frozenset({"codex"}),records[0]["id"],lambda *_:None)
        store.complete_with_output(task_id,"fixture report")
        self.assertEqual(3,len(attachments.list_files(event,"root:om_artifact_task",frozenset({"codex"}))))
        received = []
        self.assertEqual("sent",attachments.send(event,"root:om_artifact_task",frozenset({"codex"}),records[0]["id"],
                                                lambda name,stream:received.append((name,stream.read()))))
        self.assertEqual(records[0]["sha256"],hashlib.sha256(received[0][1]).hexdigest())
        with store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual([],snapshot_inputs(db,binding["context_id"],"codex"))

    def test_artifact_stage_rejects_secret_and_symlink_before_registration(self):
        from tools.codex_assets.feishu_engineering_agent.attachments import AttachmentError
        from tools.codex_assets.feishu_engineering_agent.artifacts import publish_artifacts,prepare_stage
        self.policy.update(engineering_enabled=True,rate_limit_count=10)
        self.policy["repositories"]["codex"].update(
            allowed_modes=["explain","review","edit"],edit_strategy="worktree",
            worktree_root=str(self.tmp.parent / (self.tmp.name+"-out-worktrees")),commit_enabled=True,
            verification_commands=[["git","diff","--check"]])
        cfg = self.agent_config()
        store = feishu_codex_bot.StateStore(cfg.state_db)
        bot = feishu_codex_bot.FeishuCodexBot(cfg,mock.Mock(),mock.Mock(),store)
        task = self.event(message_id="om_artifact_secret",text="修复日志异常")
        task.header = types.SimpleNamespace(tenant_key="tenant")
        task.event.message.chat_type = "p2p"
        bot.on_message(task)
        task_id = store.pending()[0]["id"]
        self.assertTrue(store.claim_queued(task_id))
        binding = bot._engineering_executor.binding(task_id)
        stage = prepare_stage(cfg,task_id)
        bad = stage/"runtime.log"
        bad.write_bytes(cfg.agent_openai_api_key.encode())
        with self.assertRaises(AttachmentError):
            publish_artifacts(cfg,store,task_id,binding,"fixture report")
        bad.unlink()
        bad.symlink_to(cfg.state_db)
        with self.assertRaises(AttachmentError):
            publish_artifacts(cfg,store,task_id,binding,"fixture report")
        with store._connect() as db:
            self.assertEqual(0,db.execute("SELECT COUNT(*) FROM engineering_task_artifacts").fetchone()[0])

    def test_shared_accounting_identity_serializes_workers_across_repositories(self):
        import threading
        other_home = tempfile.TemporaryDirectory(prefix="feishu-other-repo-")
        self.addCleanup(other_home.cleanup)
        other = pathlib.Path(other_home.name)
        (other/".git").mkdir()
        self.policy["repositories"]["other"] = {"path":str(other),"allowed_modes":["review"],"allowed_open_ids":[]}
        cfg = self.agent_config()
        intake = AgentTaskIntake(cfg)
        jobs = []
        entered = threading.Event()
        release = threading.Event()
        runner = mock.Mock()
        def run_once(job, context):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("fixture wait timeout")
            return feishu_codex_bot.ExecutionResult("done")
        runner.run.side_effect = run_once
        transport = mock.Mock()
        transport.resolve_sources.return_value = ""
        bot = feishu_codex_bot.FeishuCodexBot(cfg,transport,runner,intake.store)
        for repo,key in (("codex","serial-fixture-001"),("other","serial-fixture-002")):
            record = intake.submit_task(repo,"review","检查测试",key)
            jobs.append(bot._decode_job(intake.spool.get(record["id"]),intake.store.queued_task(record["id"])))
        with mock.patch.object(bot.jobs,"get",side_effect=jobs+[SystemExit,SystemExit]), mock.patch.object(bot.jobs,"task_done"):
            threads = [threading.Thread(target=bot.worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(["queued","running"],sorted(intake.store.task_status(j.task_id) for j in jobs))
                self.assertEqual(1,runner.run.call_count)
            finally:
                release.set()
                for thread in threads:
                    thread.join(timeout=6)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(2,runner.run.call_count)
        self.assertEqual(["completed","completed"],[intake.store.task_status(j.task_id) for j in jobs])

    def test_outward_chunks_redact_configured_secret_before_splitting(self):
        cfg = self.agent_config()
        transport = mock.Mock()
        store = feishu_codex_bot.StateStore(cfg.state_db)
        bot = feishu_codex_bot.FeishuCodexBot(cfg,transport,mock.Mock(),store)
        bot._send_chunks(cfg.target_chat_id,"x"*495+cfg.agent_openai_api_key+"tail","om_redact")
        payload = "".join(call.args[1] for call in transport.send_text.call_args_list)
        self.assertNotIn(cfg.agent_openai_api_key,payload)
        self.assertIn("[redacted]",payload)

    def test_explicit_native_goal_admission_and_multi_turn_delivery(self):
        self.policy.update(engineering_enabled=True,rate_limit_count=10)
        hooks=self.tmp/"hooks-goal"
        hooks.mkdir()
        (hooks/"pre-push").write_text("#!/bin/sh\nexit 1\n")
        (hooks/"pre-push").chmod(0o755)
        self.policy["deny_push_hooks_path"]=str(hooks)
        worktrees=self.tmp.parent/(self.tmp.name+"-goal-worktrees")
        self.addCleanup(lambda:__import__("shutil").rmtree(worktrees,ignore_errors=True))
        self.policy["repositories"]["codex"].update(
            allowed_modes=["explain","review","edit"],edit_strategy="worktree",
            worktree_root=str(worktrees),commit_enabled=True,native_goal_token_budget=2000,
            native_goal_gateway_evidence_sha256=hashlib.sha256(b"synthetic qualification only").hexdigest(),
            verification_commands=[["git","diff","--check"]])
        cfg=self.agent_config()
        store=feishu_codex_bot.StateStore(cfg.state_db)
        transport=mock.Mock()
        runner=feishu_codex_bot.CodexRunner(cfg)
        runner.worktrees=mock.Mock()
        bot=feishu_codex_bot.FeishuCodexBot(cfg,transport,runner,store)
        for index,case in enumerate(("goal","goal_budget")):
            task=self.event(message_id="om_goal_"+str(index),text="/goal 具体回归目标")
            task.header=types.SimpleNamespace(tenant_key="tenant")
            task.event.message.chat_type="p2p"
            bot.on_message(task)
            self.assertEqual(1,len(store.pending()))
            task_id=store.pending()[0]["id"]
            job=bot._decode_job(bot.spool.get(task_id),store.queued_task(task_id))
            with store._connect() as db:
                admitted=db.execute("SELECT * FROM engineering_native_goals WHERE task_id=?",(task_id,)).fetchone()
                self.assertEqual(2000,admitted["token_budget"])
                self.assertEqual("",admitted["objective_sha256"])
            self.assertTrue(store.claim_queued(task_id))
            working=worktrees/("task-"+str(task_id))
            working.mkdir(parents=True)
            runner.worktrees.prepare.return_value=(working,"codex/feishu-"+str(task_id))
            runner.worktrees.snapshot.return_value="fixture-before"
            runner.worktrees.verify_and_commit.return_value="a"*40
            runner.worktrees.verify_and_commit.reset_mock()
            with native_process_fixture(self,mode="workspace-write",answer="完成目标",case=case) as (popen,processes):
                if case=="goal":
                    result=runner.run(job,persistent_session=True)
                    self.assertEqual("a"*40,result.commit_hash)
                    self.assertIn("完成目标",result.text)
                    bot._engineering_executor.finish(job,result,None)
                    store.complete_with_output(task_id,result.text)
                    runner.worktrees.verify_and_commit.assert_called_once()
                else:
                    with self.assertRaises(feishu_codex_bot.CodexOutcomeUnknown):
                        runner.run(job,persistent_session=True)
                    store.finish_unsuccessful(task_id,"unknown","GoalBudgetLimited")
                    runner.worktrees.verify_and_commit.assert_not_called()
                self.assertIn("features.goals=true",popen.call_args.args[0])
                self.assertIn("goals.max_goal_token_budget=2000",popen.call_args.args[0])
                self.assertEqual(1,popen.call_count)
            self.assertEqual(0,processes[0].returncode)
            with store._connect() as db:
                receipt=db.execute("SELECT * FROM engineering_native_goals WHERE task_id=?",(task_id,)).fetchone()
                self.assertEqual("complete" if case=="goal" else "budgetLimited",receipt["observed_status"])
                self.assertEqual(64,len(receipt["objective_sha256"]))
                turns=db.execute("SELECT * FROM engineering_native_goal_turns WHERE task_id=? ORDER BY sequence",(task_id,)).fetchall()
                self.assertEqual(2 if case=="goal" else 1,len(turns))
                self.assertTrue(all(turn["status"]=="completed" for turn in turns))
                parent=db.execute("SELECT turn_id,status FROM engineering_native_turns WHERE task_id=?",(task_id,)).fetchone()
                self.assertEqual(turns[-1]["turn_id"],parent["turn_id"])
                self.assertEqual("completed" if case=="goal" else "failed",parent["status"])

    def test_native_goal_is_explicitly_opt_in_and_requires_edit_policy(self):
        self.policy.update(engineering_enabled=True,rate_limit_count=10)
        cfg=self.agent_config()
        store=feishu_codex_bot.StateStore(cfg.state_db)
        transport,runner=mock.Mock(),mock.Mock()
        bot=feishu_codex_bot.FeishuCodexBot(cfg,transport,runner,store)
        task=self.event(message_id="om_goal_disabled",text="/goal 具体回归目标")
        task.header=types.SimpleNamespace(tenant_key="tenant")
        task.event.message.chat_type="p2p"
        bot.on_message(task)
        self.assertFalse(store.pending())
        self.assertIn("未启用","".join(call.args[1] for call in transport.send_text.call_args_list))
        runner.run.assert_not_called()
        for bad in (True,999,200001,"2000",2000):
            self.policy["repositories"]["codex"]["native_goal_token_budget"]=bad
            self.write_policy()
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError,"native_goal_token_budget"):
                self.config()

    def test_agent_intake_rejects_in_place_edit_before_execution(self) -> None:
        self.policy["repositories"]["codex"].update(
            {
                "allowed_modes": ["explain", "review", "edit"],
                "verification_commands": [["git", "diff", "--check"]],
            }
        )
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "worktree_root"):
            self.agent_config()
        # Recheck at the execution boundary even for a directly constructed
        # configuration that did not pass through the file loader.
        self.policy["repositories"]["codex"].update({"allowed_modes": ["explain", "review"], "agent_allowed_modes": ["explain", "review"]})
        self.write_policy()
        base = self.config()
        unsafe = dataclasses.replace(base, repositories={"codex": dataclasses.replace(
            base.repository("codex"), allowed_modes=frozenset(("explain", "review", "edit")), edit_strategy="in_place", agent_allowed_modes=frozenset(("explain", "review", "edit")))})
        intake = AgentTaskIntake(unsafe)
        with mock.patch.object(feishu_codex_bot.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "worktree 隔离"):
                intake.submit_task("codex", "edit", "修复问题", "in-place-refused")
            runner = feishu_codex_bot.CodexRunner(unsafe)
            job = feishu_codex_bot.BotJob(8, "agent:fixture", "oc_target", f"agent:{os.getuid()}",
                                         "task", "codex", "edit", "修复问题")
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "worktree 隔离"):
                runner.run(job)
        popen.assert_not_called()
        self.assertEqual([], intake.store.pending())

    def test_explicit_worktree_mode_records_local_commit(self) -> None:
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        hook = hooks / "pre-push"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        self.policy["deny_push_hooks_path"] = str(hooks)
        self.policy["repositories"]["codex"].update(
            {
                "allowed_modes": ["explain", "review", "edit"],
                "edit_strategy": "worktree",
                "worktree_root": str(self.tmp.parent / f"{self.tmp.name}-worktrees"),
                "verification_commands": [["git", "diff", "--check"]],
            }
        )
        self.write_policy()
        runner = feishu_codex_bot.CodexRunner(self.agent_config())
        worktree = self.tmp.parent / f"{self.tmp.name}-worktrees" / "task-9"
        runner.worktrees = mock.Mock()
        runner.worktrees.prepare.return_value = (worktree, "codex/feishu-9")
        runner.worktrees.snapshot.return_value = "before"
        runner.worktrees.verify_and_commit.return_value = "a" * 40
        job = feishu_codex_bot.BotJob(
            9, "om_9", "oc_target", f"agent:{os.getuid()}", "task", "codex", "edit", "修复问题"
        )
        with native_process_fixture(self, mode="workspace-write", answer="已修改") as (popen, processes):
            result = runner.run(job)
        self.assertEqual(0, processes[0].returncode)
        self.assertEqual("codex/feishu-9", result.branch_name)
        self.assertEqual("a" * 40, result.commit_hash)
        self.assertTrue(result.text.startswith("本地交付：branch=codex/feishu-9, commit=" + "a" * 40 + "\n"))
        self.assertIn("未执行 push", result.text)
        self.assertIn("app-server", popen.call_args.args[0])
        self.assertEqual(str(worktree), popen.call_args.kwargs["cwd"])
        self.assertFalse(any("当前隔离 worktree" in str(argument) for argument in popen.call_args.args[0]))

    def test_worktree_manager_creates_branch_and_local_commit(self) -> None:
        repository = self.tmp / "real-repo"
        subprocess.run(["rtk", "git", "init", str(repository)], check=True, capture_output=True, text=True)
        subprocess.run(
            ["rtk", "git", "-C", str(repository), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "init"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(["rtk", "git", "-C", str(repository), "config", "user.name", "Test"], check=True)
        subprocess.run(["rtk", "git", "-C", str(repository), "config", "user.email", "test@example.com"], check=True)
        hooks = self.tmp / "hooks-real"
        hooks.mkdir()
        hook = hooks / "pre-push"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        self.policy["default_repo"] = "real"
        self.policy["deny_push_hooks_path"] = str(hooks)
        self.policy["repositories"]["real"] = {
            "path": str(repository),
            "allowed_modes": ["edit"],
            "allowed_open_ids": [],
            "edit_strategy": "worktree",
            "worktree_root": str(self.tmp / "worktrees"),
            "verification_commands": [["git", "diff", "--check"]],
        }
        self.write_policy()
        config = self.config()
        manager = feishu_codex_bot.WorktreeManager(config)
        worktree, branch = manager.create(23, config.repository("real"))
        before_snapshot = manager.snapshot(worktree)
        (worktree / "change.txt").write_text("safe change\n", encoding="utf-8")
        with self.sandboxed_git_checks(config):
            commit_hash = manager.verify_and_commit(
                worktree,
                config.repository("real"),
                23,
                before_snapshot,
            )
        self.assertEqual("codex/feishu-23", branch)
        self.assertRegex(commit_hash, r"^[0-9a-f]{40}$")
        self.assertEqual("", manager._git(repository, ["status", "--porcelain"]))

        # The real Git fixture exercises continuing the exact original branch,
        # not a fresh worktree and not only mocked identity checks.
        policy = config.repository("real")
        target = feishu_codex_bot.ResumeTarget(
            "01979c6c-0354-7000-8000-000000000001", worktree, 23, branch, commit_hash,
        )
        manager.require_resume_base(target, policy)
        before = manager.snapshot(worktree)
        (worktree / "change.txt").write_text("second verified change\n", encoding="utf-8")
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "uncommitted changes"):
            manager.require_resume_base(target, policy)
        manager.require_resume_base(target, policy, clean=False)
        with self.sandboxed_git_checks(config):
            second_commit = manager.verify_and_commit(worktree, policy, 24, before)
        self.assertNotEqual(commit_hash, second_commit)
        self.assertEqual(commit_hash, manager._git(worktree, ["rev-parse", "HEAD^"]))
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "HEAD changed"):
            manager.require_resume_base(target, policy)
        manager.require_resume_base(
            feishu_codex_bot.ResumeTarget(target.thread_id, worktree, 23, branch, second_commit),
            policy,
        )
        self.assertEqual("", manager._git(repository, ["status", "--porcelain"]))

    def test_running_process_can_only_be_canceled_by_owner(self) -> None:
        runner = feishu_codex_bot.CodexRunner(self.config())
        owner_process = FakeProcess()
        other_process = FakeProcess()
        runner._running = {1: ("ou_owner", owner_process), 2: ("ou_other", other_process)}
        self.assertFalse(runner.cancel_task(2, "ou_owner"))
        self.assertTrue(runner.cancel_task(1, "ou_owner"))
        self.assertTrue(owner_process.terminated)
        self.assertFalse(other_process.terminated)

    def test_long_replies_are_chunked_with_sequence_headers(self) -> None:
        chunks = feishu_codex_bot.split_reply("x" * 1200, 500)
        self.assertEqual(3, len(chunks))
        self.assertTrue(chunks[0].startswith("[1/3]"))
        self.assertTrue(all(len(chunk) <= 500 for chunk in chunks))

    def test_single_instance_lock_rejects_second_owner(self) -> None:
        first = feishu_codex_bot.SingleInstanceLock(self.tmp / "instance.lock")
        second = feishu_codex_bot.SingleInstanceLock(self.tmp / "instance.lock")
        first.acquire()
        self.addCleanup(first.release)
        with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "已有"):
            second.acquire()

    def test_check_budget_reads_metadata_with_intake_disabled(self) -> None:
        self.agent_config()
        self.policy["agent_intake_enabled"] = False
        self.policy["repositories"]["codex"]["agent_allowed_modes"] = []
        self.write_policy()
        args = self.env_args("check-budget")
        from tools.codex_assets.feishu_engineering_agent import budget
        empty = {"data": [], "page": 1, "page_size": 100, "total": 0,
                 "total_pages": 0, "total_is_capped": False}
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(budget, "read_spend_page", return_value=empty) as logs, \
             mock.patch.object(feishu_codex_bot, "StateStore") as store, \
             mock.patch.object(feishu_codex_bot, "CodexRunner") as runner, \
             mock.patch.object(feishu_codex_bot, "FeishuTransport") as transport, \
             mock.patch("builtins.print") as output:
            self.assertEqual(0, feishu_codex_bot.run(args))
        receipt = json.loads(output.call_args.args[0])
        self.assertTrue(receipt["key_info_verified"])
        self.assertTrue(receipt["unused_session_log_read_verified"])
        self.assertFalse(receipt["model_called"])
        self.assertFalse(receipt["request_level_hard_cap_verified"])
        self.assertFalse(receipt["final_settlement_verified"])
        self.assertEqual("1", receipt["provider_cumulative_spend_usd"])
        self.assertNotIn(self.agent_key, output.call_args.args[0])
        self.assertNotIn("fixture-agent", output.call_args.args[0])
        self.assertNotIn("gateway.example", output.call_args.args[0])
        logs.assert_called_once()
        self.assertEqual(self.agent_key, logs.call_args.args[1])
        for constructor in (store, runner, transport):
            constructor.assert_not_called()
        self.assertFalse((self.tmp / "state.sqlite3").exists())

    def test_check_budget_refuses_nonempty_unused_session_and_shared_key_fallback(self) -> None:
        self.agent_config()
        self.policy["agent_intake_enabled"] = False
        self.write_policy()
        from tools.codex_assets.feishu_engineering_agent import budget
        # The ordinary fixture returns a matching but nonempty request page.
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "网关预检失败"):
                feishu_codex_bot.run(self.env_args("check-budget"))
        del self.values["FEISHU_AGENT_OPENAI_API_KEY"]
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": self.agent_key}, clear=True), \
             mock.patch.object(budget, "read_key_info") as read:
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "网关预检失败"):
                feishu_codex_bot.run(self.env_args("check-budget"))
        read.assert_not_called()
        self.assertFalse((self.tmp / "state.sqlite3").exists())

    def test_send_test_requires_explicit_confirmation(self) -> None:
        args = self.env_args("send-test")
        fake_transport = mock.Mock()
        with mock.patch.object(feishu_codex_bot, "FeishuTransport", return_value=fake_transport):
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "外部写操作"):
                feishu_codex_bot.run(args)
        fake_transport.send_text.assert_not_called()

    def test_discover_owner_only_prints_sender_from_target_chat(self) -> None:
        args = self.env_args("discover-owner")
        fake_transport = mock.Mock()

        def start(callback: object) -> None:
            callback(self.event())
            callback(self.event(message_id="om_2", chat_id="oc_other"))

        fake_transport.start.side_effect = start
        with mock.patch.object(feishu_codex_bot, "FeishuTransport", return_value=fake_transport), mock.patch("builtins.print") as output:
            self.assertEqual(0, feishu_codex_bot.run(args))
        rendered = [call.args[0] for call in output.call_args_list if call.args]
        self.assertIn('{"allowed_open_ids": ["ou_owner"]}', rendered)

    def test_transport_uses_error_log_level_to_avoid_connection_ticket_logs(self) -> None:
        transport = object.__new__(feishu_codex_bot.FeishuTransport)
        transport.config = self.config()
        transport.lark = types.SimpleNamespace(
            LogLevel=types.SimpleNamespace(ERROR="error"),
            EventDispatcherHandler=builder_factory(),
            ws=types.SimpleNamespace(Client=mock.Mock()),
        )
        callback,recall = mock.Mock(),mock.Mock()
        transport.start(callback,recall_callback=recall)
        handler=transport.lark.EventDispatcherHandler.builder.return_value
        handler.register_p2_im_message_receive_v1.assert_called_once_with(callback)
        handler.register_p2_im_message_recalled_v1.assert_called_once_with(recall)
        self.assertEqual("error", transport.lark.ws.Client.call_args.kwargs["log_level"])


    def test_private_spool_replays_only_queued_after_restart(self) -> None:
        config, store, first, original = self.queued_agent("queued-restart-1")
        restarted = feishu_codex_bot.FeishuCodexBot(
            config, mock.Mock(), mock.Mock(), feishu_codex_bot.StateStore(config.state_db)
        )
        restarted.recover_pending()
        recovered = restarted.jobs.get_nowait()
        self.assertEqual((original.task_id, original.task), (recovered.task_id, recovered.task))
        self.assertEqual("queued", restarted.store.task_status(original.task_id))
        self.assertFalse(restarted.jobs.qsize())
        restarted.refill_pending()
        self.assertEqual(0, restarted.jobs.qsize())  # no duplicate enqueue

    def test_running_is_unknown_and_never_replayed_after_restart(self) -> None:
        config, store, bot, job = self.queued_agent("running-restart-1")
        self.assertTrue(store.claim_queued(job.task_id))
        restarted = feishu_codex_bot.FeishuCodexBot(
            config, mock.Mock(), mock.Mock(), feishu_codex_bot.StateStore(config.state_db)
        )
        restarted.recover_pending()
        self.assertEqual("unknown", restarted.store.task_status(job.task_id))
        self.assertEqual(0, restarted.jobs.qsize())
        self.assertFalse((restarted.spool.root / f"{job.task_id}.json").exists())
        restarted.transport.send_text.assert_not_called()
        restarted.recover_pending()
        restarted.transport.send_text.assert_not_called()

    def test_legacy_queued_without_spool_is_unknown_not_automatically_retried(self) -> None:
        config = self.config()
        store = feishu_codex_bot.StateStore(config.state_db)
        with store._connect() as db:
            task_id = insert_legacy_task(db, "om_old", "ou_owner", "codex", "explain")
        bot = feishu_codex_bot.FeishuCodexBot(config, mock.Mock(), mock.Mock(), store)
        bot.recover_pending()
        self.assertEqual("unknown", store.task_status(task_id))
        self.assertEqual(0, bot.jobs.qsize())

    def test_queued_spool_rechecks_policy_and_permissions(self) -> None:
        config, store, bot, job = self.queued_agent("changed-policy-1")
        self.policy["repositories"]["codex"]["agent_allowed_modes"] = ["explain"]
        self.write_policy()
        changed = feishu_codex_bot.FeishuCodexBot(
            self.config(), mock.Mock(), mock.Mock(), store
        )
        changed.recover_pending()
        self.assertEqual("unknown", store.task_status(job.task_id))
        self.assertEqual(0, changed.jobs.qsize())

    def test_spool_rejects_world_readable_payload_and_foreign_file(self) -> None:
        config, store, bot, job = self.queued_agent("private-payload-1")
        path = bot.spool.root / f"{job.task_id}.json"
        self.assertEqual(0, path.stat().st_mode & 0o077)
        path.chmod(0o644)
        bot.recover_pending()
        self.assertEqual("unknown", store.task_status(job.task_id))
        self.assertEqual(0, bot.jobs.qsize())



    def test_fifo_payload_cannot_block_recovery(self) -> None:
        _config, store, bot, job = self.queued_agent("fifo-payload-1")
        path = bot.spool.root / f"{job.task_id}.json"
        path.unlink()
        os.mkfifo(path, mode=0o600)
        # A bounded child makes a regression fail instead of hanging the suite.
        probe = subprocess.run(
            [sys.executable, "-c", "\n".join((
                "import pathlib, sys",
                "from tools.codex_assets.feishu_task_spool import TaskSpool, SpoolError",
                "try:",
                "    TaskSpool(pathlib.Path(sys.argv[1])).get(int(sys.argv[2]))",
                "except SpoolError:",
                "    sys.exit(0)",
                "sys.exit(1)",
            )), str(bot.spool.root), str(job.task_id)],
            cwd=str(pathlib.Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(0, probe.returncode, probe.stderr)
        bot.recover_pending()
        self.assertEqual("unknown", store.task_status(job.task_id))
        self.assertEqual(0, bot.jobs.qsize())

    def test_poll_grace_does_not_race_with_new_incoming_task(self) -> None:
        config = self.config()
        store = feishu_codex_bot.StateStore(config.state_db)
        with store._connect() as db:
            task_id = insert_legacy_task(db, "om_grace", "ou_owner", "codex", "explain", created_at=int(time.time()))
        bot = feishu_codex_bot.FeishuCodexBot(config, mock.Mock(), mock.Mock(), store)
        bot.refill_pending()
        self.assertEqual("queued", store.task_status(task_id))
        self.assertEqual(0, bot.jobs.qsize())
        bot.recover_pending()
        self.assertEqual("unknown", store.task_status(task_id))


    def test_controller_git_rejects_external_programs_and_does_not_inherit_credentials(self) -> None:
        repo = self.tmp / "external-filter-repo"
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        marker = self.tmp / "external-command-ran"
        (repo / ".gitattributes").write_text("*.txt filter=fixture diff=fixture\n")
        (repo / "tracked.txt").write_text("base\n")
        subprocess.run(["git","-C",str(repo),"add","."],check=True)
        subprocess.run(["git","-C",str(repo),"-c","user.name=Test","-c","user.email=test@example.com",
                        "commit","-m","start"],check=True,capture_output=True)
        manager = feishu_codex_bot.WorktreeManager(self.config())
        for key in ("filter.fixture.clean","diff.fixture.textconv"):
            subprocess.run(["git","-C",str(repo),"config",key,"touch "+str(marker)],check=True)
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError,"外部过滤"):
                manager.snapshot(repo)
            self.assertFalse(marker.exists())
            subprocess.run(["git","-C",str(repo),"config","--unset",key],check=True)
        env = feishu_codex_bot.controller_git_environment({
            "PATH":"/usr/bin:/bin","OPENAI_API_KEY":"fixture","SSH_AUTH_SOCK":"fixture",
            "GITHUB_TOKEN":"fixture","GIT_CONFIG_PARAMETERS":"fixture","HOME":"/private"})
        self.assertNotIn("fixture",env.values())
        self.assertEqual("/dev/null",env["GIT_CONFIG_GLOBAL"])

    def test_unattended_worktree_rejects_sensitive_untracked_before_staging(self) -> None:
        repo_path = self.tmp / "sensitive-repo"
        subprocess.run(["rtk", "git", "init", str(repo_path)], check=True, capture_output=True)
        subprocess.run(
            ["rtk", "git", "-C", str(repo_path), "-c", "user.name=Test",
             "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "start"],
            check=True, capture_output=True,
        )
        self.policy["default_repo"] = "sensitive"
        self.policy["repositories"]["sensitive"] = {
            "path": str(repo_path),
            "allowed_modes": ["edit"],
            "edit_strategy": "worktree",
            "worktree_root": str(self.tmp / "sensitive-worktrees"),
            "verification_commands": [["git", "diff", "--check"]],
        }
        self.write_policy()
        cfg = self.config()
        manager = feishu_codex_bot.WorktreeManager(cfg)
        isolated, _branch = manager.create(77, cfg.repository("sensitive"))
        original = manager.snapshot(isolated)
        private = isolated / ".env.local"
        private.write_text("TOKEN=private-test-value\n", encoding="utf-8")
        with self.sandboxed_git_checks(cfg):
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "敏感"):
                manager.verify_and_commit(isolated, cfg.repository("sensitive"), 77, original)
        self.assertEqual("?? .env.local", manager._git(isolated, ["status", "--short"]))
        self.assertEqual("", manager._git(isolated, ["diff", "--cached", "--name-only"]))

    def test_unattended_stage_rejects_untracked_symlink_and_large_file(self) -> None:
        manager = feishu_codex_bot.WorktreeManager(self.config())
        with mock.patch.object(manager, "_git", side_effect=[
            "external\n\0", "",  # untracked and modified
        ]):
            (self.tmp / "external").symlink_to(self.tmp / "missing-target")
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "未跟踪文件"):
                manager._check_safe_stage(self.tmp)
        (self.tmp / "external").unlink()
        (self.tmp / "large.dat").write_bytes(b"x")
        with mock.patch.object(manager, "_git", side_effect=[
            "large.dat\0", "",
        ]), mock.patch.object(feishu_codex_bot.pathlib.Path, "lstat", autospec=True) as stat_call:
            # Synthetic giant file; never allocate or read 64 MiB in a test.
            stat_call.return_value.st_mode = feishu_codex_bot.stat.S_IFREG | 0o600
            stat_call.return_value.st_nlink = 1
            stat_call.return_value.st_size = 65 * 1024 * 1024
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "未跟踪文件"):
                manager._check_safe_stage(self.tmp)

    def test_codex_timeout_is_unknown_not_normal_failure(self) -> None:
        cfg = self.agent_config()
        runner = feishu_codex_bot.CodexRunner(cfg)
        job = feishu_codex_bot.BotJob(
            41, "om_timeout", "oc_target", f"agent:{os.getuid()}", "task", "codex", "review", "检查问题"
        )
        # A real subprocess receives turn/start and then stops responding.
        runner.config = dataclasses.replace(cfg,codex_timeout_sec=1)
        with native_process_fixture(self, case="timeout") as (popen, processes):
            with self.assertRaises(feishu_codex_bot.CodexOutcomeUnknown):
                runner.run(job)
        self.assertIsNotNone(processes[0].poll())
        with feishu_codex_bot.StateStore(cfg.state_db)._connect() as db:
            self.assertEqual("unknown",db.execute("SELECT status FROM engineering_native_turns WHERE task_id=41").fetchone()[0])
            self.assertIsNotNone(db.execute("SELECT 1 FROM engineering_budget_receipts WHERE task_id=41 AND phase='after'").fetchone())

    def test_worker_records_unknown_and_does_not_retry_timeout(self) -> None:
        cfg, store, _queued_bot, job = self.queued_agent("unknown-timeout-1", "只读检查")
        task_id = job.task_id
        transport = mock.Mock()
        transport.resolve_sources.return_value = ""
        runner = mock.Mock()
        runner.run.side_effect = feishu_codex_bot.CodexOutcomeUnknown("timeout")
        bot = feishu_codex_bot.FeishuCodexBot(cfg, transport, runner, store)
        with mock.patch.object(bot.jobs, "get", side_effect=[job, SystemExit]), mock.patch.object(bot.jobs, "task_done"):
            with self.assertRaises(SystemExit):
                bot.worker()
        self.assertEqual("unknown", store.task_status(task_id))
        self.assertEqual(1, runner.run.call_count)

    def test_retired_sender_cannot_launch_runner_or_worker(self) -> None:
        cfg = self.agent_config()
        store = feishu_codex_bot.StateStore(cfg.state_db)
        with store._connect() as db:
            task_id = insert_legacy_task(db, "om_retired", "ou_owner", "codex", "review")
        job = feishu_codex_bot.BotJob(task_id, "om_retired", "oc_target", "ou_owner",
                                    "task", "codex", "review", "只读检查")
        runner = feishu_codex_bot.CodexRunner(cfg)
        with mock.patch.object(feishu_codex_bot.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "共享执行身份已退役"):
                runner.run(job)
        popen.assert_not_called()
        fake_runner = mock.Mock()
        bot = feishu_codex_bot.FeishuCodexBot(cfg, mock.Mock(), fake_runner, store)
        with mock.patch.object(bot.jobs, "get", side_effect=[job, SystemExit]), mock.patch.object(bot.jobs, "task_done"):
            with self.assertRaises(SystemExit):
                bot.worker()
        fake_runner.run.assert_not_called()
        self.assertEqual("unknown", store.task_status(task_id))

    def test_late_cancel_cannot_acknowledge_model_completion(self) -> None:
        cfg, store, bot, job = self.queued_agent("late-cancel-1")
        bot.transport.resolve_sources.return_value = ""

        def return_after_cancel(*args, **kwargs):
            self.assertEqual("requested", store.request_agent_cancel(job.task_id, job.sender_open_id))
            return feishu_codex_bot.ExecutionResult("已返回模型结果")

        bot.runner.run.side_effect = return_after_cancel
        with mock.patch.object(bot.jobs, "get", side_effect=[job, SystemExit]), \
                mock.patch.object(bot.jobs, "task_done"):
            with self.assertRaises(SystemExit):
                bot.worker()
        self.assertEqual("unknown", store.task_status(job.task_id))
        self.assertTrue(store.cancel_requested(job.task_id))
        with store._connect() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM engineering_task_outputs WHERE task_id=?", (job.task_id,)
            ).fetchone())
        bot.runner.run.assert_called_once()
        restarted = feishu_codex_bot.FeishuCodexBot(cfg, mock.Mock(), mock.Mock(), store)
        restarted.recover_pending()
        self.assertEqual("unknown", store.task_status(job.task_id))
        self.assertEqual(0, restarted.jobs.qsize())

    def test_notification_failure_preserves_completed_receipt(self) -> None:
        cfg, store, bot, job = self.queued_agent("notification-failure-1")
        bot.transport.resolve_sources.return_value = ""
        bot.runner.run.return_value = feishu_codex_bot.ExecutionResult("已完成")
        with mock.patch.object(bot, "_send_chunks", side_effect=RuntimeError("fixture transport failure")), \
                mock.patch.object(bot.jobs, "get", side_effect=[job, SystemExit]), \
                mock.patch.object(bot.jobs, "task_done"):
            with self.assertRaises(SystemExit):
                bot.worker()
        self.assertEqual("completed", store.task_status(job.task_id))
        bot._record_task_failure(job, "unknown", "LateFailure")
        self.assertEqual("completed", store.task_status(job.task_id))
        with store._connect() as db:
            row = db.execute(
                "SELECT body,body_sha256 FROM engineering_task_outputs WHERE task_id=?", (job.task_id,)
            ).fetchone()
        self.assertEqual("已完成", row["body"])
        self.assertEqual(hashlib.sha256("已完成".encode("utf-8")).hexdigest(), row["body_sha256"])
        self.assertEqual("completed", store.request_agent_cancel(job.task_id, job.sender_open_id))
        self.assertFalse(store.cancel_requested(job.task_id))
        bot.runner.run.assert_called_once()

    def test_transport_sdk_exception_does_not_expose_payload(self) -> None:
        transport = object.__new__(feishu_codex_bot.FeishuTransport)
        with mock.patch.object(transport, "_send_message", side_effect=RuntimeError("fixture-sensitive-payload")):
            with self.assertRaisesRegex(feishu_codex_bot.FeishuCodexError, "RuntimeError") as caught:
                transport.send_text("oc_target", "fixture message", "om_target")
        self.assertNotIn("fixture-sensitive-payload", str(caught.exception))

    def test_completed_model_with_lost_git_receipt_stays_unknown_after_restart(self) -> None:
        self.policy["repositories"]["codex"].update({
            "allowed_modes": ["edit"], "edit_strategy": "worktree", "commit_enabled": True,
            "worktree_root": str(self.tmp.parent / f"{self.tmp.name}-worktrees"),
        })
        cfg, store, bot, job = self.queued_agent("lost-git-receipt-1", "修复测试", "edit")
        bot.transport.resolve_sources.return_value = ""
        bot.runner.run.return_value = feishu_codex_bot.ExecutionResult(
            "修复完成", branch_name=f"codex/feishu-{job.task_id}", commit_hash="a" * 40,
            worktree_path=cfg.repository("codex").worktree_root / f"task-{job.task_id}")
        with mock.patch.object(store, "record_result", side_effect=sqlite3.OperationalError("fixture disk error")), \
                mock.patch.object(bot.jobs, "get", side_effect=[job, SystemExit]), \
                mock.patch.object(bot.jobs, "task_done"):
            with self.assertRaises(SystemExit):
                bot.worker()
        self.assertEqual("unknown", store.task_status(job.task_id))
        bot.runner.run.assert_called_once()
        restarted = feishu_codex_bot.FeishuCodexBot(cfg, mock.Mock(), mock.Mock(), store)
        restarted.recover_pending()
        self.assertEqual("unknown", store.task_status(job.task_id))
        self.assertEqual(0, restarted.jobs.qsize())
        repeated = AgentTaskIntake(cfg).submit_task("codex", "edit", "修复测试", "lost-git-receipt-1")
        self.assertEqual(job.task_id, repeated["id"])
        self.assertEqual("unknown", repeated["status"])
        self.assertFalse(repeated["created"])


def builder_factory() -> object:
    handler = mock.Mock()
    handler.register_p2_im_message_receive_v1.return_value = handler
    handler.register_p2_im_message_recalled_v1.return_value = handler
    handler.build.return_value = object()
    return types.SimpleNamespace(builder=mock.Mock(return_value=handler))


if __name__ == "__main__":
    unittest.main()
