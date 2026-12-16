"""Synthetic native subprocess used by production-runner regression tests."""
import contextlib
import os
import subprocess
import sys
from unittest import mock

from tools.codex_assets import feishu_codex_bot

NATIVE_THREAD = "018f0000-0000-7000-8000-000000000011"

NATIVE_FIXTURE = r"""
import json, sys, time
answer, expected_mode, expected_cwd, case = sys.argv[1:]
tid = "018f0000-0000-7000-8000-000000000011"
turn = "018f0000-0000-7000-8000-000000000012"
def read():
    return json.loads(sys.stdin.readline())
def emit(value):
    print(json.dumps(value), flush=True)
def reply(req, result):
    emit({"id": req["id"], "result": result})
def event(method, **params):
    emit({"method": method, "params": params})
req = read()
assert req["method"] == "initialize"
reply(req, {"userAgent": "fixture"})
assert read()["method"] == "initialized"
req = read()
assert req["method"] == "thread/start"
p = req["params"]
assert p["cwd"] == expected_cwd and p["sandbox"] == expected_mode
assert p["modelProvider"] == "feishu_agent_gateway" and p["model"] == "fixture-model"
assert p["approvalPolicy"] == "on-request" and p["approvalsReviewer"] == "user"
reply(req, {"thread":{"id":tid,"cwd":expected_cwd,"ephemeral":False,
                       "modelProvider":"feishu_agent_gateway","status":{"type":"idle"}},
            "cwd":expected_cwd,"model":"fixture-model","modelProvider":"feishu_agent_gateway",
            "sandbox":{"type":"readOnly" if expected_mode=="read-only" else "workspaceWrite","networkAccess":False},
            "approvalPolicy":"on-request","approvalsReviewer":"user"})
req = read()
if case in ("goal","goal_budget"):
    if case=="goal_budget":
        turn="018f0000-0000-7000-8000-000000000014"
    assert req["method"]=="thread/goal/set"
    assert req["params"]["threadId"]==tid and req["params"]["origin"]=="user"
    objective=req["params"]["objective"]
    assert "当前隔离 worktree" in objective and "具体回归目标" in objective
    assert req["params"]["tokenBudget"]==2000 and req["params"]["status"]=="active"
    goal={"threadId":tid,"objective":objective,"tokenBudget":2000,"tokensUsed":0,
          "timeUsedSeconds":0,"status":"active"}
    reply(req,{"goal":goal})
    event("thread/goal/updated",threadId=tid,turnId=None,goal=goal)
    for index,current in enumerate([turn,"018f0000-0000-7000-8000-000000000013"]):
        event("turn/started",threadId=tid,turn={"id":current,"status":"inProgress","items":[]})
        goal=dict(goal,tokensUsed=20*(index+1),timeUsedSeconds=index+1)
        if case=="goal_budget":
            goal.update(status="budgetLimited",tokensUsed=2000)
        elif index==1:
            goal.update(status="complete")
        event("thread/goal/updated",threadId=tid,turnId=current,goal=goal)
        event("item/completed",threadId=tid,turnId=current,item={"type":"agentMessage","text":answer,"phase":"final_answer"})
        event("turn/completed",threadId=tid,turn={"id":current,"status":"completed","items":[],"error":None})
        if goal["status"]!="active":
            break
    req=read()
    assert req["method"]=="thread/goal/get" and req["params"]=={"threadId":tid}
    reply(req,{"goal":goal})
    req=read()
    assert req["method"]=="thread/read" and req["params"]=={"threadId":tid,"includeTurns":False}
    reply(req,{"thread":{"id":tid,"status":{"type":"idle"}}})
    req=read()
    assert req["method"]=="thread/unsubscribe"
    reply(req,{"status":"unsubscribed"})
    assert not sys.stdin.readline()
    sys.exit(0)
assert req["method"] == "turn/start" and req["params"]["threadId"] == tid
prompt = req["params"]["input"][0]["text"]
assert ("当前隔离 worktree" if expected_mode=="workspace-write" else "只读") in prompt
event("turn/started", threadId=tid, turn={"id":turn,"status":"inProgress","items":[]})
reply(req, {"turn":{"id":turn,"status":"inProgress"}})
if case == "timeout":
    time.sleep(120)
if case == "disconnect":
    sys.exit(1)
if case == "wrong_turn":
    event("turn/completed",threadId=tid,turn={"id":"018f0000-0000-7000-8000-000000000099","status":"completed","items":[]})
    sys.exit(0)
if case == "question":
    emit({"id": 17, "method":"item/tool/requestUserInput",
          "params":{"threadId":tid,"turnId":turn,"questions":[
              {"id":"route","question":"选择方案","options":[{"label":"A"},{"label":"B"}]}]}})
    result=read()
    assert result == {"id":17,"result":{"answers":{"route":{"answers":["A"]}}}}
    event("serverRequest/resolved",threadId=tid,requestId=17)
if case == "permission":
    path=expected_cwd+"/permission.log"
    entry={"path":{"type":"path","path":path},"access":"read"}
    emit({"id":17,"method":"item/permissions/requestApproval",
          "params":{"threadId":tid,"turnId":turn,"cwd":expected_cwd,
                    "permissions":{"fileSystem":{"entries":[entry],"read":[path]},"network":None}}})
    assert read()=={"id":17,"result":{"permissions":{"fileSystem":{"entries":[entry]}},"scope":"turn"}}
    event("serverRequest/resolved",threadId=tid,requestId=17)
event("item/completed",threadId=tid,turnId=turn,item={"type":"agentMessage","text":answer,"phase":"final_answer"})
event("turn/completed",threadId=tid,turn={"id":turn,"status":"completed","items":[],"error":None})
req=read()
assert req["method"]=="thread/unsubscribe" and req["params"]=={"threadId":tid}
reply(req,{"status":"unsubscribed"})
assert not sys.stdin.readline()
if case == "nonzero":
    sys.exit(7)
"""

@contextlib.contextmanager
def native_process_fixture(test, mode="read-only", answer="完成", case="normal", before_launch=None):
    real_popen = subprocess.Popen
    processes = []
    def launch(command, **kwargs):
        test.assertIn("app-server", command)
        test.assertNotIn("exec", command)
        test.assertEqual(["--listen","stdio://"],command[-2:])
        test.assertEqual(subprocess.PIPE,kwargs["stdin"])
        if before_launch is not None:
            before_launch(command, **kwargs)
        proc = real_popen([sys.executable,"-u","-c",NATIVE_FIXTURE,
                           answer,mode,kwargs["cwd"],case],
                          cwd=str(test.tmp),env={"PATH":os.defpath},
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                          bufsize=0,start_new_session=True)
        processes.append(proc)
        return proc
    with mock.patch.object(feishu_codex_bot.subprocess,"Popen",side_effect=launch) as popen:
        yield popen, processes
