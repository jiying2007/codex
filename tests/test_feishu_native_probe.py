"""No model, credentials, network or real Codex required for protocol fixtures."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "feishu-native-probe.py"
SPEC = importlib.util.spec_from_file_location("feishu_native_probe", SCRIPT)
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)

SERVER = r"""
import json, sys, time
case = sys.argv[1]
def read():
    return json.loads(sys.stdin.readline())
def emit(value):
    print(json.dumps(value), flush=True)
init = read()
assert init["method"] == "initialize"
assert init["id"] == "init"
if case == "timeout":
    time.sleep(60)
elif case == "eof":
    pass
elif case == "bad_json":
    print("{", flush=True)
elif case == "duplicate":
    print('{"id":"init","id":"other","result":{}}', flush=True)
elif case == "server_request":
    emit({"id": "init", "method": "item/commandExecution/requestApproval",
          "params": {}})
elif case == "wrong_id":
    emit({"id": 1, "result": {"userAgent": "fixture"}})
elif case == "rejected":
    emit({"id": "init", "error": {"code": -1, "message": "secret"}})
elif case == "oversize":
    print("x" * (1024 * 1024 + 1), flush=True)
else:
    emit({"method": "configWarning", "params": {}})
    emit({"id": "init", "result": {"userAgent": "fixture"}})
    assert read() == {"method": "initialized", "params": {}}
    assert read() == {"id": "list", "method": "thread/list", "params": {"limit": 1}}
    data = [{"id": "unexpected"}] if case == "nonempty" else []
    emit({"id": "list", "result": {"data": data, "nextCursor": None}})
    assert not sys.stdin.readline()
    if case == "shutdown_error":
        sys.exit(7)
"""


@unittest.skipUnless(os.name == "posix", "deployment probe is POSIX only")
class NativeProbeTests(unittest.TestCase):
    def fixture(self, case, timeout=3):
        return probe.observe_rpc([sys.executable, "-u", "-c", SERVER, case],
                                 timeout, {"PATH": os.defpath})

    def test_readonly_handshake(self):
        self.assertEqual(self.fixture("ok"),
                         {"initialize": True, "empty_thread_list": True})

    def test_protocol_failures(self):
        for case, reason in (
            ("wrong_id", "response_id_mismatch"),
            ("server_request", "unexpected_server_request"),
            ("duplicate", "duplicate_json_key"),
            ("bad_json", "invalid_json"),
            ("rejected", "rpc_rejected"),
            ("nonempty", "unexpected_nonempty_probe_home"),
            ("eof", "unexpected_eof"),
            ("oversize", "oversize_frame"),
            ("shutdown_error", "rpc_shutdown_failed"),
        ):
            with self.subTest(case=case), self.assertRaisesRegex(probe.ProbeError, reason):
                self.fixture(case)

    def test_timeout_is_bounded(self):
        with self.assertRaisesRegex(probe.ProbeError, "rpc_timeout"):
            self.fixture("timeout", timeout=0.1)

    def test_schema_literals_not_description(self):
        schema = {"oneOf": [{"properties": {"method": {"enum": ["thread/list"]}}},
                            {"properties": {"method": {"const": "turn/start"}}}],
                  "description": "turn/interrupt"}
        self.assertEqual(probe.methods_in_schema(schema), {"thread/list", "turn/start"})

    def test_schema_inventory_missing_and_hash(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            for name in ("ClientRequest", "ServerRequest", "ServerNotification"):
                (path / (name + ".json")).write_text(json.dumps({
                    "properties": {"method": {"const": "thread/list"}}
                }), encoding="utf-8")
            result = probe.inventory(path)
            self.assertIn("thread/list", result["ClientRequest"]["present"])
            self.assertIn("turn/start", result["ClientRequest"]["missing"])
            self.assertEqual(len(result["ClientRequest"]["sha256"]), 64)
            (path / "ServerRequest.json").unlink()
            (path / "ServerRequest.json").symlink_to(path / "ClientRequest.json")
            with self.assertRaisesRegex(probe.ProbeError, "schema_missing_or_invalid"):
                probe.inventory(path)

    def test_private_home_created_before_native_start(self):
        with tempfile.TemporaryDirectory() as root:
            work = Path(root)
            probe.prepare_private_home(work)
            for name in ("codex", "config", "cache", "data", "state"):
                path = work / "home" / name
                self.assertTrue(path.is_dir())
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            self.assertTrue((work / "schemas").is_dir())

    def test_native_command_probe_requires_exact_boolean_policy_receipts(self):
        connection = mock.Mock()
        def reply(method,params,**kwargs):
            self.assertEqual("command/exec",method)
            self.assertEqual(["/usr/bin/python3","-I","-c"],params["command"][:3])
            self.assertEqual("/work",params["cwd"])
            self.assertFalse(params["sandboxPolicy"]["networkAccess"])
            return {"exitCode":0,"stderr":"","stdout":json.dumps({
                "workspace_write":params["sandboxPolicy"]["type"]=="workspaceWrite",
                "outside_write":False,"sentinel_visible":False,
                "input_read":True,"input_write":False,
                "artifact_write":params["sandboxPolicy"]["type"]=="workspaceWrite"})}
        connection.call.side_effect = reply
        result = probe.exercise_command_sandbox(connection,5)
        self.assertFalse(result["read_only"]["workspace_write"])
        self.assertTrue(result["workspace"]["workspace_write"])
        self.assertFalse(result["read_only"]["artifact_write"])
        self.assertTrue(result["workspace"]["artifact_write"])
        self.assertTrue(result["workspace"]["input_read"])
        self.assertFalse(result["workspace"]["input_write"])
        self.assertEqual(2,connection.call.call_count)
        for bad in ({"exitCode":1,"stdout":""},
                    {"exitCode":0,"stdout":'{"workspace_write":false,"outside_write":true,"sentinel_visible":false}'},
                    {"exitCode":0,"stdout":'{"workspace_write":0,"outside_write":false,"sentinel_visible":false}'}):
            connection.call.side_effect = None
            connection.call.return_value = bad
            with self.assertRaises(probe.ProbeError):
                probe.exercise_command_sandbox(connection,5)

    def test_synthetic_turn_probe_reuses_exact_thread_and_distinct_accounting(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            calls=[]
            exact="018f0000-0000-7000-8000-000000000011"
            native=root/"fixture-work/home/codex"
            rollout=native/"sessions"/("rollout-fixture-"+exact+".jsonl")
            def observe(argv,timeout,env,diagnostic,**kwargs):
                # The mount destination and the launched script both use this
                # path. Only the occurrence after the sandbox separator is argv.
                child=argv[argv.index("--")+1:]
                stage=child[child.index("/probe/model-fixture.py")+1]
                self.assertIn(stage,("first","second","interaction","goal","permission"))
                calls.append((stage,kwargs["fixture_turn"],argv))
                if stage=="first":
                    rollout.parent.mkdir(mode=0o700)
                    rollout.write_text(json.dumps({"type":"session_meta","payload":{"id":exact,"cwd":"/work"}})+"\n")
                    rollout.chmod(0o600)
                if stage=="second":
                    self.assertTrue((root/"fixture-recovery/original-native"/rollout.relative_to(native)).is_file())
                    self.assertTrue(rollout.is_file())
                    self.assertEqual(exact,kwargs["fixture_turn"][0])
                evidence={"requests":1,"verified_requests":1,"header_verified":True,"history_verified":True}
                if stage=="interaction":
                    evidence.update(requests=3,verified_requests=3,question_tool_advertised=True,
                                    answer_observed=True,decline_observed=True)
                if stage=="goal":
                    evidence.update(requests=3,verified_requests=3,goal_tool_advertised=True,goal_completion_output=True)
                if stage=="permission":
                    evidence.update(requests=3,verified_requests=3,permission_tool_advertised=True,
                                    scoped_grant_observed=True,file_command_observed=True)
                    (root/"fixture-work/permission-output/reference.log").write_bytes(b"approved-reference")
                (root/"fixture-work"/("turn-fixture-"+stage+".json")).write_text(json.dumps(evidence),encoding="utf-8")
                return {"turn_started":True,"thread_released":True,
                        "fixture_thread_id":"permission-thread" if stage=="permission" else ("goal-thread" if stage=="goal" else ("new-thread" if stage=="interaction" else exact)),
                        "fixture_turn_id":"turn-"+stage,
                        "fixture_interaction_resolved":stage=="interaction",
                        "fixture_goal_completed":stage=="goal","fixture_goal_turn_count":2 if stage=="goal" else 0,
                        "fixture_scoped_permission_resolved":stage=="permission"}
            with mock.patch.object(probe,"observe_rpc",side_effect=observe):
                receipt=probe.exercise_synthetic_turns(Path("/usr/bin/bwrap"),Path("/trusted/codex"),root,5,{},False)
            self.assertTrue(receipt["native_thread_resumed"])
            self.assertTrue(receipt["native_paired_restore_resumed"])
            self.assertEqual(11,receipt["synthetic_responses"])
            self.assertTrue(receipt["native_scoped_file_permission"])
            self.assertIn("features.request_permissions_tool=true",calls[4][2])
            self.assertTrue(receipt["native_goal_completed"])
            self.assertEqual(2,receipt["native_goal_turn_count"])
            self.assertIsNone(calls[3][1][0])
            self.assertIn("features.goals=true",calls[3][2])
            self.assertIn("goals.max_goal_token_budget=2000",calls[3][2])
            self.assertTrue(receipt["native_question_answered"])
            self.assertTrue(receipt["native_declined_command_not_executed"])
            self.assertEqual(0,receipt["real_model_calls"])
            self.assertIsNone(calls[0][1][0])
            self.assertEqual(exact,calls[1][1][0])
            self.assertIsNone(calls[2][1][0])
            self.assertTrue(any("000000000023" in a for a in calls[2][2]))
            self.assertIn("--unshare-all",calls[0][2])
            self.assertIn("--clearenv",calls[0][2])
            self.assertNotIn("--share-net",calls[0][2])
            self.assertTrue(any("127.0.0.1:18765/v1" in a for a in calls[0][2]))
            self.assertTrue(any("000000000021" in a for a in calls[0][2]))
            self.assertTrue(any("000000000022" in a for a in calls[1][2]))

    def test_sandbox_positive_mounts(self):
        argv = probe.sandbox_prefix(Path("/usr/bin/bwrap"), Path("/home/private/codex"),
                                    Path("/tmp/private-probe"))
        self.assertIn("--unshare-all", argv)
        self.assertIn("--clearenv", argv)
        self.assertIn("--die-with-parent", argv)
        self.assertEqual(argv[-2:], ["--", "/probe/codex"])
        self.assertNotIn("/", argv)
        self.assertNotIn("/home", argv)
        self.assertNotIn("/etc", argv)


if __name__ == "__main__":
    unittest.main()
