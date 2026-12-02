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
ACCOUNTING = {"first":"018f0000-0000-4000-8000-000000000021",
              "second":"018f0000-0000-4000-8000-000000000022"}


def sse_output(stage):
    response_id = "resp_feishu_reference_" + stage
    output = FIRST_OUTPUT if stage=="first" else SECOND_OUTPUT
    events = [
        {"type":"response.created","response":{"id":response_id}},
        {"type":"response.output_item.done","item":{
            "type":"message","role":"assistant","id":"msg_"+stage,
            "content":[{"type":"output_text","text":output}]}},
        {"type":"response.completed","response":{"id":response_id,"usage":{
            "input_tokens":0,"input_tokens_details":None,"output_tokens":0,
            "output_tokens_details":None,"total_tokens":0}}},
    ]
    return "".join("event: "+e["type"]+"\ndata: "+json.dumps(e)+"\n\n" for e in events).encode()


def main():
    stage = sys.argv[1]
    if stage not in ACCOUNTING:
        return 2
    if os.environ.get("CODEX_HOME") != "/work/home/codex" or not Path("/probe/codex").is_file():
        return 2
    observation = {"requests":0,"header_verified":False,"history_verified":False}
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
                if (observation["requests"] != 1 or self.path != "/v1/responses"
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
                current = FIRST_INPUT if stage=="first" else SECOND_INPUT
                if current not in serialized:
                    self.send_error(400)
                    return
                if stage=="second" and (FIRST_INPUT not in serialized or FIRST_OUTPUT not in serialized):
                    self.send_error(400)
                    return
                observation["history_verified"] = True
                body = sse_output(stage)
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
    if process.returncode or observation != {"requests":1,"header_verified":True,"history_verified":True}:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
