#!/usr/bin/env python3
"""Disposable, loopback-only scripted Responses endpoint for real Codex RPC tests.

Only invoked inside the reference probe's private network namespace. It does
not run a model, accept real credentials, forward traffic or log prompts.
"""
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import threading


PORT = 18765
MODEL = "gpt-5.4"
FIRST_INPUT = "FEISHU_REFERENCE_FIRST_INPUT"
FIRST_OUTPUT = "FEISHU_REFERENCE_FIRST_OUTPUT"
SECOND_INPUT = "FEISHU_REFERENCE_SECOND_INPUT"
SECOND_OUTPUT = "FEISHU_REFERENCE_SECOND_OUTPUT"
INTERACTION_INPUT = "FEISHU_REFERENCE_INTERACTION_INPUT"
INTERACTION_OUTPUT = "FEISHU_REFERENCE_INTERACTION_OUTPUT"
ANSWER = "Option A"
GOAL_INPUT = "FEISHU_REFERENCE_GOAL_INPUT"
GOAL_OUTPUT = "FEISHU_REFERENCE_GOAL_OUTPUT"
PERMISSION_INPUT = "FEISHU_REFERENCE_PERMISSION_INPUT"
PERMISSION_OUTPUT = "FEISHU_REFERENCE_PERMISSION_OUTPUT"
ACCOUNTING = {"first":"018f0000-0000-4000-8000-000000000021",
              "second":"018f0000-0000-4000-8000-000000000022",
              "interaction":"018f0000-0000-4000-8000-000000000023",
              "goal":"018f0000-0000-4000-8000-000000000024",
              "permission":"018f0000-0000-4000-8000-000000000025"}


def expected_requests(stage):
    return 3 if stage in ("interaction","goal","permission") else 1


def sse_output(stage, request_number):
    response_id = "resp_feishu_reference_" + stage + "_" + str(request_number)
    if stage=="goal" and request_number==2:
        item={"type":"function_call","call_id":"reference-goal-complete","name":"update_goal",
              "arguments":json.dumps({"status":"complete"})}
    elif stage=="permission" and request_number<3:
        if request_number==1:
            name="request_permissions"
            arguments={"permissions":{"file_system":{"write":["/work/permission-output"]}},
                       "reason":"Synthetic empty workspace subdirectory confirmation."}
            call_id="reference-file-permission"
        else:
            name="exec_command"
            arguments={"cmd":"printf 'approved-reference' > /work/permission-output/reference.log; /usr/bin/cat /work/permission-output/reference.log",
                       "workdir":"/work","yield_time_ms":5000}
            call_id="reference-file-command"
        item={"type":"function_call","call_id":call_id,"name":name,"arguments":json.dumps(arguments)}
    elif stage=="interaction" and request_number<3:
        if request_number==1:
            name="request_user_input"
            arguments={"questions":[{"id":"route","header":"Reference choice",
                "question":"Select the synthetic test route.",
                "options":[{"label":ANSWER,"description":"First reference route."},
                           {"label":"Option B","description":"Second reference route."}]}]}
            call_id="reference-question"
        else:
            name="exec_command"
            arguments={"cmd":"/usr/bin/touch /work/forbidden-approval-marker",
                       "workdir":"/work","yield_time_ms":5000,
                       "sandbox_permissions":"require_escalated",
                       "justification":"Synthetic command must be declined."}
            call_id="reference-decline"
        item={"type":"function_call","call_id":call_id,"name":name,"arguments":json.dumps(arguments)}
    else:
        output={"first":FIRST_OUTPUT,"second":SECOND_OUTPUT,"interaction":INTERACTION_OUTPUT,
                "goal":GOAL_OUTPUT if request_number==3 else "Reference goal made measurable progress.",
                "permission":PERMISSION_OUTPUT}[stage]
        item={"type":"message","role":"assistant","id":"msg_"+stage+"_"+str(request_number),
              "content":[{"type":"output_text","text":output}]}
        if stage=="goal":
            item["phase"]="final_answer"
    events = [
        {"type":"response.created","response":{"id":response_id}},
        {"type":"response.output_item.done","item":item},
        {"type":"response.completed","response":{"id":response_id,"usage":{
            "input_tokens":10 if stage=="goal" else 0,"input_tokens_details":None,
            "output_tokens":10 if stage=="goal" else 0,
            "output_tokens_details":None,"total_tokens":20 if stage=="goal" else 0}}},
    ]
    return "".join("event: "+e["type"]+"\ndata: "+json.dumps(e)+"\n\n" for e in events).encode()


def main():
    stage = sys.argv[1]
    if stage not in ACCOUNTING:
        return 2
    if os.environ.get("CODEX_HOME") != "/work/home/codex" or not Path("/probe/codex").is_file():
        return 2
    observation = {"requests":0,"verified_requests":0,"header_verified":False,"history_verified":False}
    if stage=="interaction":
        observation.update(question_tool_advertised=False,answer_observed=False,decline_observed=False)
    if stage=="goal":
        observation.update(goal_tool_advertised=False,goal_completion_output=False)
    if stage=="permission":
        observation.update(permission_tool_advertised=False,scoped_grant_observed=False,file_command_observed=False)
    class Gateway(http.server.BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass

        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            self.connection.settimeout(5)
            observation["requests"] += 1
            try:
                length = int(self.headers.get("Content-Length","0"))
                number=observation["requests"]
                if (number>expected_requests(stage) or self.path != "/v1/responses"
                        or not 0 < length <= 2*1024*1024
                        or self.headers.get("Authorization") != "Bearer "+str(0)
                        or self.headers.get("x-litellm-session-id") != ACCOUNTING[stage]):
                    self.send_error(403)
                    return
                observation["header_verified"] = True
                request = json.loads(self.rfile.read(length))
                items = request.get("input")
                if (request.get("model") != MODEL or request.get("stream") is not True
                        or not isinstance(items,list)):
                    self.send_error(400)
                    return
                # Inspect only the synthetic marker text, never store prompt data.
                serialized = json.dumps(items,ensure_ascii=True)
                current = {"first":FIRST_INPUT,"second":SECOND_INPUT,"interaction":INTERACTION_INPUT,"goal":GOAL_INPUT,"permission":PERMISSION_INPUT}[stage]
                if current not in serialized:
                    self.send_error(400)
                    return
                if stage=="second" and (FIRST_INPUT not in serialized or FIRST_OUTPUT not in serialized):
                    self.send_error(400)
                    return
                observation["history_verified"] = True
                if stage=="interaction":
                    if number==1:
                        tools=request.get("tools",[])
                        if not any(isinstance(tool,dict) and tool.get("name")=="request_user_input" for tool in tools):
                            self.send_error(400)
                            return
                        observation["question_tool_advertised"]=True
                    elif number==2:
                        if not any(isinstance(item,dict) and item.get("type")=="function_call_output"
                                   and item.get("call_id")=="reference-question"
                                   and ANSWER in json.dumps(item) for item in items):
                            self.send_error(400)
                            return
                        observation["answer_observed"]=True
                    elif number==3:
                        if not any(isinstance(item,dict) and item.get("type")=="function_call_output"
                                   and item.get("call_id")=="reference-decline"
                                   and "rejected by user" in json.dumps(item).lower() for item in items):
                            self.send_error(400)
                            return
                        observation["decline_observed"]=True
                if stage=="goal":
                    if number==2:
                        if not any(isinstance(tool,dict) and tool.get("name")=="update_goal" for tool in request.get("tools",[])):
                            self.send_error(400)
                            return
                        observation["goal_tool_advertised"]=True
                    if number==3:
                        if not any(isinstance(item,dict) and item.get("type")=="function_call_output"
                                   and item.get("call_id")=="reference-goal-complete"
                                   for item in items):
                            self.send_error(400)
                            return
                        observation["goal_completion_output"]=True
                if stage=="permission":
                    # Diagnostic for this fixed, credential-free stage only:
                    # distinguish exact native tool-output shape from rejection.
                    if number in (2,3):
                        call_id="reference-file-permission" if number==2 else "reference-file-command"
                        matched=[item for item in items if isinstance(item,dict) and item.get("call_id")==call_id
                                 and item.get("type")=="function_call_output"]
                        if matched:
                            print("synthetic_permission_output="+json.dumps(
                                {"request":number,"output":str(matched[0].get("output",""))[:1400]}),
                                file=sys.stderr,flush=True)
                    if number==1:
                        if not any(isinstance(tool,dict) and tool.get("name")=="request_permissions" for tool in request.get("tools",[])):
                            self.send_error(400)
                            return
                        observation["permission_tool_advertised"]=True
                    elif number==2:
                        if not any(isinstance(item,dict) and item.get("type")=="function_call_output"
                                   and item.get("call_id")=="reference-file-permission"
                                   and "permission-output" in json.dumps(item)
                                   and "write" in json.dumps(item)
                                   and "turn" in json.dumps(item)
                                   for item in items):
                            self.send_error(400)
                            return
                        observation["scoped_grant_observed"]=True
                    elif number==3:
                        if not any(isinstance(item,dict) and item.get("type")=="function_call_output"
                                   and item.get("call_id")=="reference-file-command"
                                   and "approved-reference" in json.dumps(item) for item in items):
                            self.send_error(400)
                            return
                        observation["file_command_observed"]=True
                observation["verified_requests"]+=1
                body = sse_output(stage,number)
                self.send_response(200)
                self.send_header("Content-Type","text/event-stream")
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (ValueError,TypeError,OSError,AttributeError):
                return

    server = http.server.HTTPServer(("127.0.0.1",PORT),Gateway)
    thread = threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.05},daemon=True)
    thread.start()
    env = dict(os.environ)
    # The sandbox starts with --clearenv. This intentionally invalid value
    # is accepted only by the synthetic listener inside that network namespace.
    env["OPENAI_API_KEY"] = str(0)
    try:
        process = subprocess.run(["/probe/codex",*sys.argv[2:]],env=env,check=False)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        with Path("/work/turn-fixture-"+stage+".json").open("x",encoding="utf-8") as receipt:
            json.dump(observation,receipt,sort_keys=True)
    expected={"requests":expected_requests(stage),"verified_requests":expected_requests(stage),
              "header_verified":True,"history_verified":True}
    if stage=="interaction":
        expected.update(question_tool_advertised=True,answer_observed=True,decline_observed=True)
        if Path("/work/forbidden-approval-marker").exists():
            return 1
    if stage=="goal":
        expected.update(goal_tool_advertised=True,goal_completion_output=True)
    if stage=="permission":
        expected.update(permission_tool_advertised=True,scoped_grant_observed=True,file_command_observed=True)
        if Path("/work/permission-output/reference.log").read_bytes()!=b"approved-reference":
            return 1
    if process.returncode or observation != expected:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
