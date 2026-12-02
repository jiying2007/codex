"""Exact native turn lifecycle; no paid request or real external service."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import sys
import unittest

from tools.codex_assets.feishu_engineering_agent.native_rpc import NativeRpc
from tools.codex_assets.feishu_engineering_agent.native_session import (
    NativeSession, NativeTurnError,
)

THREAD = "018f0000-0000-7000-8000-000000000001"
TURN = "018f0000-0000-7000-8000-000000000002"
OTHER = "018f0000-0000-7000-8000-000000000003"
SERVER = r"""
import json, sys
case, tid, turn, other = sys.argv[1:]
def read():
    return json.loads(sys.stdin.readline())
def emit(value):
    print(json.dumps(value), flush=True)
def reply(request, result):
    emit({"id": request["id"], "result": result})
def event(method, **params):
    emit({"method": method, "params": params})
req = read()
assert req["method"] == "initialize"
reply(req, {"userAgent": "fixture"})
assert read()["method"] == "initialized"
req = read()
assert req["method"] == ("thread/resume" if case == "resume" else "thread/start")
assert req["params"]["approvalPolicy"] == "on-request"
assert req["params"]["approvalsReviewer"] == "user"
if case == "resume":
    assert req["params"]["threadId"] == tid and req["params"]["excludeTurns"] is True
assert req["params"]["cwd"] == "/work"
assert req["params"]["modelProvider"] == "fixture-provider"
assert req["params"]["sandbox"] == "read-only"
reply(req, {"thread": {"id": tid, "cwd": "/work", "ephemeral": False,
                       "modelProvider": "fixture-provider", "status": {"type": "idle"}},
            "cwd": "/work", "model": "fixture-model", "modelProvider": "fixture-provider",
            "approvalPolicy": "on-request", "approvalsReviewer": "user",
            "sandbox": {"type": "readOnly", "networkAccess": case == "unsafe"}})
if case in ("unsafe", "no_turn", "resume"):
    assert not sys.stdin.readline()
    sys.exit(0)
req = read()
if case in ("goal_pause","goal_drift"):
    assert req["method"]=="thread/goal/set"
    assert req["params"]=={"threadId":tid,"objective":"fixture task","tokenBudget":2000,
                           "status":"active","origin":"user"}
    goal={"threadId":tid,"objective":"fixture task","tokenBudget":2000,
          "tokensUsed":0,"timeUsedSeconds":0,"status":"active"}
    reply(req,{"goal":goal})
    event("thread/goal/updated",threadId=tid,turnId=None,goal=goal)
    event("turn/started",threadId=tid,turn={"id":turn,"status":"inProgress","items":[]})
    if case=="goal_drift":
        goal=dict(goal,objective="changed without permission")
        event("thread/goal/updated",threadId=tid,turnId=turn,goal=goal)
    else:
        control=read()
        assert control["method"]=="thread/goal/set"
        assert control["params"]=={"threadId":tid,"status":"paused","origin":"user"}
        goal=dict(goal,status="paused",tokensUsed=10,timeUsedSeconds=1)
        reply(control,{"goal":goal})
        event("thread/goal/updated",threadId=tid,turnId=turn,goal=goal)
        control=read()
        assert control["method"]=="turn/interrupt"
        assert control["params"]=={"threadId":tid,"turnId":turn}
        reply(control,{})
        event("turn/completed",threadId=tid,turn={"id":turn,"status":"interrupted","items":[],"error":None})
        control=read()
        assert control["method"]=="thread/goal/get"
        reply(control,{"goal":goal})
        control=read()
        assert control["method"]=="thread/read"
        reply(control,{"thread":{"id":tid,"status":{"type":"idle"}}})
    assert not sys.stdin.readline()
    sys.exit(0)
assert req["method"] == "turn/start"
assert req["params"]["threadId"] == tid
assert req["params"]["input"] == [{"type": "text", "text": "fixture task", "text_elements": []}]
def started():
    event("turn/started", threadId=tid, turn={"id": turn, "status": "inProgress", "items": []})
def completed(status="completed"):
    event("turn/completed", threadId=tid,
          turn={"id": turn, "status": status, "items": [], "error": None})
if case == "bad_start":
    started()
    reply(req, {"turn": {"id": other, "status": "inProgress"}})
elif case == "early_done":
    started()
    completed()
    reply(req, {"turn": {"id": turn, "status": "completed"}})
else:
    started()
    reply(req, {"turn": {"id": turn, "status": "inProgress"}})
    if case in ("interactive", "unrouted", "foreign_request", "unresolved", "submitted_unresolved"):
        emit({"id": 9, "method": "item/commandExecution/requestApproval",
              "params": {"threadId": other if case == "foreign_request" else tid,
                         "turnId": turn, "command": "fixture-only"}})
        if case == "interactive":
            control = read()
            assert control["method"] == "turn/steer"
            assert control["params"]["expectedTurnId"] == turn
            reply(control, {"turnId": turn})
            assert read() == {"id": 9, "result": {"decision": "decline"}}
            event("serverRequest/resolved", threadId=tid, requestId=9)
        if case == "submitted_unresolved":
            assert read() == {"id": 9, "result": {"decision": "decline"}}
            completed()
        if case == "unresolved":
            completed()
    if case == "interrupt":
        control = read()
        assert control["method"] == "turn/interrupt"
        assert control["params"] == {"threadId": tid, "turnId": turn}
        reply(control, {})
        completed("interrupted")
    elif case in ("interactive", "normal", "failed"):
        event("item/completed", threadId=other, turnId=other,
              item={"type": "agentMessage", "text": "foreign"})
        event("item/completed", threadId=tid, turnId=turn,
              item={"type": "commandExecution", "aggregatedOutput": "private tool output"})
        event("item/completed", threadId=tid, turnId=turn,
              item={"type": "agentMessage", "text": "progress", "phase": "commentary"})
        event("item/completed", threadId=tid, turnId=turn,
              item={"type": "agentMessage", "text": "result", "phase": "final_answer"})
        completed("failed" if case == "failed" else "completed")
assert not sys.stdin.readline()
"""


@contextmanager
def session(case):
    process = subprocess.Popen([sys.executable, "-u", "-c", SERVER, case, THREAD, TURN, OTHER],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, env={"PATH": os.defpath}, bufsize=0)
    rpc = NativeRpc(process, allow_server_requests=True)
    value = NativeSession(rpc)
    try:
        value.initialize(timeout=3)
        yield value
    finally:
        rpc.close()
        process.stdin.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        process.stdout.close()


def bind(value, resume_id=None):
    return value.open_thread(cwd="/work", model="fixture-model", provider="fixture-provider",
                             mode="read-only", resume_id=resume_id, timeout=3)


def execute(value, on_request=lambda *_: False, authorize=lambda _: True):
    return value.run_turn("fixture task", authorize=authorize, on_request=on_request, timeout=3)


class NativeSessionTests(unittest.TestCase):
    def test_completed_and_failed_receipts_are_distinct_and_tool_logs_excluded(self):
        for case, status in (("normal", "completed"), ("failed", "failed")):
            with self.subTest(case=case), session(case) as value:
                self.assertEqual(bind(value).thread_id, THREAD)
                receipt = execute(value)
                self.assertEqual((receipt.thread_id, receipt.turn_id, receipt.status, receipt.text),
                                 (THREAD, TURN, status, "result"))
                with self.assertRaisesRegex(NativeTurnError, "invalid_turn_start_state"):
                    execute(value)

    def test_resume_exact_identity_and_unsafe_policy(self):
        with session("resume") as value:
            self.assertEqual(bind(value, THREAD).thread_id, THREAD)
        with session("unsafe") as value:
            with self.assertRaisesRegex(NativeTurnError, "thread_policy_or_identity_mismatch"):
                bind(value)

    def test_no_paid_turn_without_authorization(self):
        with session("no_turn") as value:
            bind(value)
            with self.assertRaisesRegex(NativeTurnError, "turn_not_authorized"):
                execute(value, authorize=lambda _: False)

    def test_terminal_before_start_ack_and_mismatch(self):
        with session("early_done") as value:
            bind(value)
            self.assertEqual(execute(value).status, "completed")
        with session("bad_start") as value:
            bind(value)
            with self.assertRaisesRegex(NativeTurnError, "turn_identity_mismatch"):
                execute(value)

    def test_interaction_and_live_steer(self):
        with session("interactive") as value:
            bind(value)
            tokens = []
            def route(token, params):
                self.assertEqual(params["command"], "fixture-only")
                tokens.append(token)
                with self.assertRaisesRegex(NativeTurnError, "control_not_authorized"):
                    value.steer("blocked", authorize=lambda *_: False)
                value.steer("new requirement", authorize=lambda t, u, op:
                            (t, u, op) == (THREAD, TURN, "steer"), timeout=2)
                with self.assertRaisesRegex(NativeTurnError, "interaction_not_authorized"):
                    value.respond(token, {"decision": "accept"}, authorize=lambda *_: False)
                value.respond(token, {"decision": "decline"}, authorize=lambda *_: True, timeout=2)
                with self.assertRaisesRegex(NativeTurnError, "interaction_scope_mismatch"):
                    value.respond(token, {"decision": "accept"}, authorize=lambda *_: True)
                return True
            self.assertEqual(execute(value, on_request=route).status, "completed")
            self.assertEqual(len(tokens), 1)

    def test_unrouted_foreign_and_unresolved_request_fail_closed(self):
        for case, reason, route in (
            ("unrouted", "interaction_not_routed", lambda *_: False),
            ("foreign_request", "unexpected_interaction_scope", lambda *_: True),
            ("unresolved", "terminal_with_unresolved_interactions", lambda *_: True),
        ):
            with self.subTest(case=case), session(case) as value:
                bind(value)
                with self.assertRaisesRegex(NativeTurnError, reason):
                    execute(value, on_request=route)

    def test_interaction_deadline_stops_wait_without_auto_response(self):
        with session("unrouted") as value:
            bind(value)
            tokens = []
            def route(token, params):
                tokens.append(token)
                return True
            with self.assertRaisesRegex(NativeTurnError,"interaction_timeout"):
                value.run_turn("fixture task",authorize=lambda _:True,on_request=route,
                               timeout=3,interaction_timeout=.1)
            self.assertEqual(1,len(tokens))
            with self.assertRaisesRegex(NativeTurnError,"no_active_turn"):
                value.respond(tokens[0],{"decision":"decline"},authorize=lambda *_:True)

    def test_submitted_response_requires_native_resolution_before_terminal(self):
        with session("submitted_unresolved") as value:
            bind(value)
            def route(token, params):
                value.respond(token,{"decision":"decline"},authorize=lambda *_:True)
                return True
            with self.assertRaisesRegex(NativeTurnError,"terminal_with_unresolved_interactions"):
                execute(value,on_request=route)

    def test_started_callback_identifies_exact_turn_once(self):
        for case in ("normal","early_done"):
            with self.subTest(case=case),session(case) as value:
                bind(value)
                seen = []
                receipt = value.run_turn("fixture task",authorize=lambda _:True,
                                         on_request=lambda *_:False,
                                         on_started=lambda thread,turn:seen.append((thread,turn)),timeout=3)
                self.assertEqual([(THREAD,TURN)],seen)
                self.assertEqual(TURN,receipt.turn_id)

    def test_goal_pause_precedes_exact_active_turn_interrupt(self):
        import threading
        with session("goal_pause") as value,ThreadPoolExecutor(max_workers=1) as pool:
            bind(value)
            started=threading.Event()
            receipts=[]
            goals=[]
            pending=pool.submit(value.run_turn,"fixture task",authorize=lambda _:True,on_request=lambda *_:False,
                                goal_token_budget=2000,on_started=lambda *_:started.set(),
                                on_goal=goals.append,on_completed=lambda *args:receipts.append(args),timeout=5)
            self.assertTrue(started.wait(2))
            with self.assertRaisesRegex(NativeTurnError,"control_not_authorized"):
                value.interrupt(authorize=lambda *_:False,timeout=2)
            value.interrupt(authorize=lambda t,u,op:(t,u,op)==(THREAD,TURN,"interrupt"),timeout=2)
            receipt=pending.result(timeout=5)
            self.assertEqual("interrupted",receipt.status)
            self.assertEqual([(THREAD,TURN,"interrupted")],receipts)
            self.assertEqual("paused",goals[-1]["status"])

    def test_native_goal_objective_drift_fails_closed(self):
        with session("goal_drift") as value:
            bind(value)
            with self.assertRaisesRegex(NativeTurnError,"goal_identity_or_budget_changed"):
                value.run_turn("fixture task",authorize=lambda _:True,on_request=lambda *_:False,
                    goal_token_budget=2000,on_started=lambda *_:None,on_goal=lambda *_:None,
                    on_completed=lambda *_:None,timeout=3)
            with self.assertRaisesRegex(NativeTurnError,"thread_release_while_running"):
                value.release_thread()

    def test_scoped_permission_only_existing_read_files_and_empty_write_subdirectories(self):
        import pathlib
        import tempfile
        from dataclasses import replace
        from tools.codex_assets.feishu_engineering_agent.native_session import ThreadBinding
        from tools.codex_assets.feishu_engineering_agent.native_interactions import response_for,PERMISSIONS,COMMAND
        from tools.codex_assets.feishu_engineering_agent.models import IntakeRejected
        with tempfile.TemporaryDirectory() as temp:
            host=pathlib.Path(temp)
            target=host/"result.log"
            target.write_text("fixture")
            target.chmod(0o600)
            binding=ThreadBinding(THREAD,"/work","fixture-model","fixture-provider","workspace-write")
            (host/"output").mkdir(mode=0o700)
            def params(path="/work/output",access="write",network=None,**extra):
                return {"threadId":THREAD,"cwd":"/work","permissions":{
                    "network":network,"fileSystem":{"entries":[{"path":{"type":"path","path":path},"access":access}]}},**extra}
            response=response_for(PERMISSIONS,params(),"approve",binding=binding,host_root=host)
            self.assertEqual({"permissions":{"fileSystem":{"entries":[
                {"path":{"type":"path","path":"/work/output"},"access":"write"}]}},"scope":"turn"},response)
            readonly=replace(binding,mode="read-only")
            self.assertEqual("turn",response_for(PERMISSIONS,params("/work/result.log",access="read"),"approve",
                                                binding=readonly,host_root=host)["scope"])
            link=host/"link.log"
            link.symlink_to(target)
            (host/"directory").mkdir()
            (host/"directory"/"existing").write_text("fixture")
            malformed=params()
            malformed["permissions"]["fileSystem"]["read"]=["/outside"]
            for request in (params("/outside/result.log"),params("/work/../result.log"),
                            params("/work"),params("/work/directory"),params("/work/link.log"),
                            params("/work/missing.log"),params("/work/result.log"),params("/work/output",access="read"),
                            params(network={"enabled":True}),
                            params(environmentId="remote"),malformed):
                with self.subTest(request=request),self.assertRaises(IntakeRejected):
                    response_for(PERMISSIONS,request,"approve",binding=binding,host_root=host)
            with self.assertRaises(IntakeRejected):
                response_for(PERMISSIONS,params(),"approve",binding=readonly,host_root=host)
            with self.assertRaises(IntakeRejected):
                response_for(PERMISSIONS,params(),"approve",binding=binding,host_root=host,protected=[host/"output"])
            with self.assertRaises(IntakeRejected):
                response_for(COMMAND,params(),"approve",binding=binding,host_root=host)
            self.assertEqual({"permissions":{},"scope":"turn"},response_for(PERMISSIONS,params(),"deny"))

    def test_interrupt_uses_exact_active_turn(self):
        with session("interrupt") as value, ThreadPoolExecutor(max_workers=1) as pool:
            bind(value)
            pending = pool.submit(execute, value)
            import time
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    value.interrupt(authorize=lambda t, u, op:
                                    (t, u, op) == (THREAD, TURN, "interrupt"), timeout=2)
                    break
                except NativeTurnError as exc:
                    if str(exc) != "no_active_turn":
                        raise
                    time.sleep(.01)
            self.assertEqual(pending.result(timeout=3).status, "interrupted")


if __name__ == "__main__":
    unittest.main()
