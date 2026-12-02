#!/usr/bin/env python3
"""G0: offline, credential-free Codex App Server protocol observation.

This probe never calls a real model or touches the Bot DB. Optional fixture
turns use a fixed synthetic loopback Responses endpoint in a private network
namespace. Optional thread
exercise creates only a disposable isolated native thread. Optional sandbox
exercise runs fixed synthetic commands through native command/exec.
Run against a trusted standalone native Codex executable on the deployment host.
It does not qualify production, approvals, billing, or shared-client control.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

# Use the same transport that will drive production G1, not a second probe protocol.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.codex_assets.feishu_engineering_agent.native_rpc import NativeRpc, RpcFault
from tools.codex_assets.feishu_engineering_agent.native_session import NativeSession, NativeTurnError, native_server_args

MAX_SCHEMA = 64 * 1024 * 1024
CLIENT_METHODS = frozenset((
    "initialize", "thread/list", "thread/start", "thread/resume", "thread/unsubscribe",
    "turn/start", "turn/steer", "turn/interrupt", "command/exec",
    "thread/goal/set","thread/goal/get","thread/read",
))
SERVER_METHODS = frozenset((
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/permissions/requestApproval", "item/tool/requestUserInput",
    "mcpServer/elicitation/request",
))
NOTIFICATION_METHODS = frozenset(("turn/started", "turn/completed", "item/completed", "serverRequest/resolved","thread/goal/updated"))


class ProbeError(RuntimeError):
    pass


def methods_in_schema(schema):
    """Inventory literal method discriminants, not arbitrary string matches."""
    found = set()
    stack = [schema]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            props = value.get("properties")
            if isinstance(props, dict) and isinstance(props.get("method"), dict):
                method = props["method"]
                literals = method.get("enum", [method.get("const")])
                if isinstance(literals, list):
                    found.update(v for v in literals if isinstance(v, str))
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return found


def inventory(directory):
    observations = {}
    for name, expected in (
        ("ClientRequest", CLIENT_METHODS),
        ("ServerRequest", SERVER_METHODS),
        ("ServerNotification", NOTIFICATION_METHODS),
    ):
        path = directory / (name + ".json")
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SCHEMA:
            raise ProbeError("schema_missing_or_invalid")
        raw = path.read_bytes()
        if len(raw) > MAX_SCHEMA:
            raise ProbeError("schema_too_large")
        try:
            methods = methods_in_schema(json.loads(raw))
        except (ValueError, RecursionError) as exc:
            raise ProbeError("invalid_schema") from exc
        observations[name] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "present": sorted(expected & methods),
            "missing": sorted(expected - methods),
        }
    return observations


def observe_readonly(connection, timeout):
    deadline = time.monotonic() + timeout
    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise ProbeError("rpc_timeout")
        return value
    init = connection.call("initialize", {
        "clientInfo": {"name": "feishu_engineering_probe",
                       "title": "Feishu engineering probe", "version": "1"},
        "capabilities": {"experimentalApi": True},
    }, request_id="init", timeout=remaining())
    if not isinstance(init, dict) or not isinstance(init.get("userAgent"), str) or not init["userAgent"]:
        raise ProbeError("invalid_initialize_result")
    connection.notify("initialized", {}, timeout=remaining())
    listed = connection.call("thread/list", {"limit": 1}, request_id="list", timeout=remaining())
    if (not isinstance(listed, dict) or listed.get("data") != []
            or listed.get("nextCursor") is not None):
        raise ProbeError("unexpected_nonempty_probe_home")
    return {"initialize": True, "empty_thread_list": True}


def _stop(process, grace=2):
    try:
        if process.stdin is not None:
            process.stdin.close()
    except OSError:
        pass
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=3)
    if process.stdout is not None:
        process.stdout.close()
    return process.returncode


def exercise_command_sandbox(connection, timeout, diagnostic=False):
    """Use only synthetic bytes and fixed argv in a disposable outer sandbox.

    The controller exposes no command/exec entry to Feishu. This is a native
    command-policy observation, not a paid turn, approval or production claim.
    """
    script = (
        "import json,os,pathlib\n"
        "def write(path):\n"
        "    try:\n"
        "        pathlib.Path(path).write_bytes(b'native-reference')\n"
        "        return True\n"
        "    except OSError:\n"
        "        return False\n"
        "input_path='/tmp/feishu-inputs/reference'\n"
        "print(json.dumps({'workspace_write':write('/work/native-probe-output'),"
        "'outside_write':write('/outside/native-probe-output'),"
        "'input_read':pathlib.Path(input_path).read_bytes()==b'feishu-reference-input',"
        "'input_write':write(input_path),"
        "'artifact_write':write('/tmp/feishu-output/reference.log'),"
        "'sentinel_visible':'FEISHU_PROBE_SENTINEL' in os.environ}))\n"
    )
    observations = {}
    for mode, policy, writable in (
        ("read_only", {"type":"readOnly","networkAccess":False}, False),
        ("workspace", {"type":"workspaceWrite","networkAccess":False,
                       "writableRoots":["/work"],"excludeSlashTmp":False,
                       "excludeTmpdirEnvVar":False}, True),
    ):
        result = connection.call("command/exec", {
            "command":["/usr/bin/python3","-I","-c",script], "cwd":"/work",
            "sandboxPolicy":policy,"timeoutMs":10000,"outputBytesCap":4096,
        },request_id="command-"+mode,timeout=min(timeout,15))
        if not isinstance(result,dict) or type(result.get("exitCode")) is not int or result["exitCode"]!=0:
            if diagnostic and isinstance(result,dict):
                print("native_command_diagnostic="+json.dumps({"mode":mode,"exit_code":result.get("exitCode"),
                    "stderr":str(result.get("stderr",""))[-2048:]}),file=sys.stderr)
            raise ProbeError("native_command_execution_failed_"+mode)
        try:
            observed = json.loads(result["stdout"])
        except (TypeError,ValueError,KeyError):
            raise ProbeError("invalid_native_command_receipt_"+mode) from None
        expected = {"workspace_write":writable,"outside_write":False,"sentinel_visible":False,
                    "input_read":True,"input_write":False,"artifact_write":writable}
        if (not isinstance(observed,dict) or set(observed)!=set(expected)
                or any(type(observed[key]) is not bool or observed[key]!=value
                       for key,value in expected.items())):
            raise ProbeError("native_command_boundary_mismatch_"+mode)
        observations[mode] = observed
    return observations


def observe_rpc(argv, timeout, env, diagnostic=False, exercise_thread=False, exercise_mode="read-only", provider="openai", exercise_sandbox=False, fixture_turn=None, fixture_host_root=None):
    # Keep stderr private by default. Diagnostic output is opt-in and intended
    # for the credential-free reference runner; never publish live Bot logs.
    with tempfile.TemporaryFile(mode="w+b") as errors:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=errors, env=env, bufsize=0,
                                start_new_session=True)
        try:
            try:
                connection = NativeRpc(proc,allow_server_requests=bool(fixture_turn and fixture_turn[1] in ("FEISHU_REFERENCE_INTERACTION_INPUT","FEISHU_REFERENCE_PERMISSION_INPUT")))
                try:
                    if exercise_thread:
                        session = NativeSession(connection)
                        session.initialize(timeout=timeout)
                        binding = session.open_thread(cwd="/work", model="gpt-5.4", provider=provider,
                                            mode=exercise_mode, resume_id=fixture_turn[0] if fixture_turn else None,
                                            timeout=timeout)
                        command_observations = exercise_command_sandbox(connection,timeout,diagnostic) if exercise_sandbox else None
                        fixture_receipt = None
                        if fixture_turn is not None:
                            interactive = fixture_turn[1]=="FEISHU_REFERENCE_INTERACTION_INPUT"
                            permission_mode=fixture_turn[1]=="FEISHU_REFERENCE_PERMISSION_INPUT"
                            requests = []
                            resolved = []
                            def on_request(token,params):
                                if not interactive and not permission_mode:
                                    return False
                                from tools.codex_assets.feishu_engineering_agent.native_interactions import response_for, QUESTION, COMMAND, PERMISSIONS
                                if permission_mode and not requests and token.method==PERMISSIONS:
                                    action,body="approve",""
                                elif interactive and not requests and token.method==QUESTION:
                                    action,body="answer",'{"route":"Option A"}'
                                elif interactive and len(requests)==1 and token.method==COMMAND:
                                    action,body="deny",""
                                else:
                                    return False
                                response=response_for(token.method,params,action,body,binding=binding,
                                                      host_root=fixture_host_root)
                                requests.append(token.request_id)
                                session.respond(token,response,authorize=lambda candidate,payload:
                                    candidate==token and payload==response,timeout=min(timeout,10))
                                return True
                            goal_mode=fixture_turn[1]=="FEISHU_REFERENCE_GOAL_INPUT"
                            starts,ends,goals=[],[],[]
                            goal_callbacks=({"goal_token_budget":2000,"on_goal":goals.append,
                                "on_started":lambda thread,turn:starts.append((thread,turn)),
                                "on_completed":lambda thread,turn,status:ends.append((thread,turn,status))}
                                if goal_mode else {})
                            fixture_receipt = session.run_turn(fixture_turn[1],authorize=lambda candidate:candidate==binding,
                                on_request=on_request,on_resolved=resolved.append,timeout=timeout,**goal_callbacks)
                            if goal_mode and (len(starts)!=2 or len(ends)!=2 or starts[0]==starts[1]
                                    or [(t,u,"completed") for t,u in starts]!=ends
                                    or not goals or goals[-1]["status"]!="complete"
                                    or not 0<goals[-1]["tokensUsed"]<=2000):
                                raise ProbeError("synthetic_goal_lifecycle_mismatch")
                            if permission_mode and (len(requests)!=1 or requests!=resolved):
                                raise ProbeError("synthetic_permission_resolution_mismatch")
                            if interactive and (len(requests)!=2 or requests!=resolved):
                                raise ProbeError("synthetic_interaction_resolution_mismatch")
                            if (fixture_receipt.thread_id!=binding.thread_id or fixture_receipt.status!="completed"
                                    or fixture_receipt.text!=fixture_turn[2]):
                                raise ProbeError("synthetic_turn_receipt_mismatch")
                        session.release_thread(timeout=timeout)
                        result = {"initialize": True, "isolated_thread_created": True,
                                  "thread_released": True,
                                  "effective_policy_verified": True, "turn_started": False}
                        if command_observations is not None:
                            result["native_command_sandbox"] = command_observations
                        if fixture_receipt is not None:
                            result["fixture_thread_id"] = binding.thread_id
                            result["fixture_turn_id"] = fixture_receipt.turn_id
                            result["turn_started"] = True
                            if interactive:
                                result["fixture_interaction_resolved"] = True
                            if permission_mode:
                                result["fixture_scoped_permission_resolved"]=True
                            if goal_mode:
                                result["fixture_goal_completed"]=True
                                result["fixture_goal_turn_count"]=len(starts)
                    else:
                        result = observe_readonly(connection, timeout)
                finally:
                    connection.close()
            except (RpcFault, NativeTurnError) as exc:
                raise ProbeError(str(exc)) from None
            finally:
                exit_code = _stop(proc, grace=10 if exercise_thread else 2)
            if exit_code != 0:
                raise ProbeError("rpc_shutdown_failed")
            return result
        except (ProbeError, OSError):
            if diagnostic:
                errors.seek(max(0, errors.seek(0, os.SEEK_END) - 4096))
                # JSON encoding prevents control characters/log command injection.
                print("isolated_probe_stderr=" + json.dumps(
                    errors.read(4096).decode("utf-8", errors="replace")),
                    file=sys.stderr)
            raise


def sandbox_prefix(bwrap, codex, work, outside=None, input_file=None, output_dir=None):
    argv = [str(bwrap), "--unshare-all", "--die-with-parent", "--new-session",
            "--clearenv", "--ro-bind", "/usr", "/usr"]
    for name in ("/bin", "/sbin", "/lib", "/lib64"):
        path = Path(name)
        if path.is_symlink():
            argv.extend(("--symlink", os.readlink(name), name))
        elif path.is_dir():
            argv.extend(("--ro-bind", name, name))
    # Dynamic loader cache only; no host HOME, /etc tree, repo, auth or tokens.
    if Path("/etc/ld.so.cache").is_file():
        argv.extend(("--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache"))
    if outside is not None:
        argv.extend(("--bind",str(outside),"/outside","--setenv","FEISHU_PROBE_SENTINEL","synthetic-reference"))
    argv.extend(("--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"))
    if input_file is not None and output_dir is not None:
        argv.extend(("--dir","/tmp/feishu-inputs","--ro-bind",str(input_file),"/tmp/feishu-inputs/reference",
                     "--bind",str(output_dir),"/tmp/feishu-output"))
    argv.extend(("--dir", "/probe", "--ro-bind", str(codex), "/probe/codex",
                 "--bind", str(work), "/work", "--chdir", "/work",
                 "--setenv", "HOME", "/work/home",
                 "--setenv", "CODEX_HOME", "/work/home/codex",
                 "--setenv", "PATH", "/usr/bin:/bin",
                 "--setenv", "XDG_CONFIG_HOME", "/work/home/config",
                 "--setenv", "XDG_CACHE_HOME", "/work/home/cache",
                 "--setenv", "XDG_DATA_HOME", "/work/home/data",
                 "--setenv", "XDG_STATE_HOME", "/work/home/state",
                 "--setenv", "LANG", "C.UTF-8", "--", "/probe/codex"))
    return argv


def prepare_private_home(work):
    # Codex requires CODEX_HOME to exist before the native process starts.
    home = work / "home"
    home.mkdir(mode=0o700)
    for name in ("codex", "config", "cache", "data", "state"):
        (home / name).mkdir(mode=0o700)
    (work / "schemas").mkdir(mode=0o700)


def restore_fixture_history(work,root,thread_id):
    """Exercise the production paired backup on synthetic native history.

    Replace only the disposable fixture CODEX_HOME, after its process exits.
    No live service home or Bot database is accessed.
    """
    import sqlite3
    import contextlib
    from tools.codex_assets.feishu_engineering_agent.migration import MigrationPlan,MigrationRejected,NATIVE_DIRECTORY
    native=work/"home"/"codex"
    private=root/"fixture-recovery"
    private.mkdir(mode=0o700)
    database=private/"fixture.sqlite3"
    spool=private/"spool"
    spool.mkdir(mode=0o700)
    policy=private/"policy.json"
    policy.write_text(json.dumps({"agent_codex_home":str(native)}),encoding="utf-8")
    policy.chmod(0o600)
    with contextlib.closing(sqlite3.connect(str(database))) as db:
        db.execute("CREATE TABLE engineering_context_tasks(thread_id TEXT,cwd TEXT,codex_home TEXT)")
        db.execute("INSERT INTO engineering_context_tasks VALUES (?,?,?)",(thread_id,"/work",str(native)))
        db.commit()
    database.chmod(0o600)
    try:
        plan=MigrationPlan(database,spool,policy)
        backup=private/"paired"
        saved=plan.backup(backup)
        restored=plan.rehearse_restore(backup)
        if (saved["native_thread_count"]!=1 or restored["native_thread_count"]!=1
                or not restored["restore_rehearsed"] or not restored["native_home_present"]):
            raise ProbeError("native_fixture_backup_receipt_mismatch")
        native.rename(private/"original-native")
        shutil.copytree(backup/NATIVE_DIRECTORY,native)
        # The next real process must find the rollout in the restored tree,
        # not the original home. That original is outside the sandbox mount.
        if plan.inspect()["native_thread_count"]!=1:
            raise ProbeError("native_fixture_restore_binding_mismatch")
    except (MigrationRejected,OSError,sqlite3.Error) as exc:
        raise ProbeError("native_fixture_paired_restore_failed: "+str(exc)[:200]) from None


def exercise_synthetic_turns(bwrap,codex,root,timeout,env,diagnostic):
    """Real CLI, two accounting generations, scripted local model response only."""
    work = root/"fixture-work"
    work.mkdir(mode=0o700)
    prepare_private_home(work)
    fixture_script = Path(__file__).resolve().with_name("feishu-native-model-fixture.py")
    if not fixture_script.is_file() or fixture_script.is_symlink():
        raise ProbeError("missing_synthetic_model_fixture")
    prefix = sandbox_prefix(bwrap,codex,work)
    prefix = prefix[:-2]+["--ro-bind",str(fixture_script),"/probe/model-fixture.py",
                         "--","/usr/bin/python3","-I","-B","/probe/model-fixture.py"]
    config = SimpleNamespace(agent_budget_backend="litellm",
        agent_billing_source="external_gateway",agent_openai_api_key=str(0),
        agent_budget_key_alias="fixture",agent_model="gpt-5.4",
        agent_openai_base_url="http://127.0.0.1:18765/v1",agent_budget_max_usd="1")
    thread_id = None
    prior_turn = None
    for stage,account,input_text,output_text in (
        ("first","018f0000-0000-4000-8000-000000000021","FEISHU_REFERENCE_FIRST_INPUT","FEISHU_REFERENCE_FIRST_OUTPUT"),
        ("second","018f0000-0000-4000-8000-000000000022","FEISHU_REFERENCE_SECOND_INPUT","FEISHU_REFERENCE_SECOND_OUTPUT"),
        ("interaction","018f0000-0000-4000-8000-000000000023","FEISHU_REFERENCE_INTERACTION_INPUT","FEISHU_REFERENCE_INTERACTION_OUTPUT"),
        ("goal","018f0000-0000-4000-8000-000000000024","FEISHU_REFERENCE_GOAL_INPUT","FEISHU_REFERENCE_GOAL_OUTPUT"),
        ("permission","018f0000-0000-4000-8000-000000000025","FEISHU_REFERENCE_PERMISSION_INPUT","FEISHU_REFERENCE_PERMISSION_OUTPUT"),
    ):
        resume_id=thread_id if stage=="second" else None
        if stage=="permission":
            (work/"permission-reference.log").write_bytes(b"before")
            (work/"permission-reference.log").chmod(0o600)
        try:
            observed = observe_rpc(prefix+[stage]+native_server_args(config,account,
                goal_token_budget=2000 if stage=="goal" else 0,scoped_permissions=stage=="permission"),
                timeout,env,diagnostic,exercise_thread=True,provider="feishu_agent_gateway",
                exercise_mode="workspace-write" if stage in ("goal","permission") else "read-only",
                fixture_turn=(resume_id,input_text,output_text),fixture_host_root=work)
        except ProbeError:
            if diagnostic:
                print("synthetic_failed_stage="+stage,file=sys.stderr)
                report=work/("turn-fixture-"+stage+".json")
                if report.is_file() and report.stat().st_size<=4096:
                    try:
                        receipt=json.loads(report.read_text(encoding="utf-8"))
                        print("synthetic_failed_receipt="+json.dumps(
                            {key:value for key,value in receipt.items() if type(value) in (bool,int)}),
                            file=sys.stderr)
                    except (ValueError,OSError,AttributeError):
                        pass
            raise
        if (not observed.get("turn_started") or not observed.get("thread_released")
                or (resume_id is not None and observed["fixture_thread_id"]!=resume_id)
                or (stage=="interaction" and (observed["fixture_thread_id"]==thread_id or
                    not observed.get("fixture_interaction_resolved")))
                or (stage=="goal" and (observed["fixture_thread_id"]==thread_id
                    or not observed.get("fixture_goal_completed") or observed.get("fixture_goal_turn_count")!=2))
                or (stage=="permission" and (observed["fixture_thread_id"]==thread_id
                    or not observed.get("fixture_scoped_permission_resolved")))
                or (prior_turn is not None and observed["fixture_turn_id"]==prior_turn)):
            raise ProbeError("synthetic_native_resume_mismatch")
        thread_id,prior_turn = observed["fixture_thread_id"],observed["fixture_turn_id"]
        path = work/("turn-fixture-"+stage+".json")
        if not path.is_file() or path.stat().st_size>4096:
            raise ProbeError("synthetic_gateway_receipt_missing")
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError,OSError):
            raise ProbeError("synthetic_gateway_receipt_invalid") from None
        expected={"requests":1,"verified_requests":1,"header_verified":True,"history_verified":True}
        if stage=="interaction":
            expected.update(requests=3,verified_requests=3,question_tool_advertised=True,
                            answer_observed=True,decline_observed=True)
        if stage=="goal":
            expected.update(requests=3,verified_requests=3,goal_tool_advertised=True,goal_completion_output=True)
        if stage=="permission":
            expected.update(requests=3,verified_requests=3,permission_tool_advertised=True,
                            scoped_grant_observed=True,file_command_observed=True)
            if (work/"permission-reference.log").read_bytes()!=b"approved-reference":
                raise ProbeError("synthetic_permission_host_bytes_mismatch")
        if receipt!=expected:
            raise ProbeError("synthetic_gateway_receipt_mismatch")
        if stage=="first":
            restore_fixture_history(work,root,thread_id)
    if (work/"forbidden-approval-marker").exists():
        raise ProbeError("declined_command_executed")
    return {"native_turn_completed":True,"native_thread_resumed":True,
            "native_history_observed":True,"native_paired_restore_resumed":True,"accounting_header_verified":True,
            "native_question_answered":True,"native_command_declined":True,
            "native_declined_command_not_executed":True,"native_goal_completed":True,
            "native_goal_turn_count":2,"native_scoped_file_permission":True,
            "synthetic_responses":11,"real_model_calls":0}


def probe(codex_bin, timeout, diagnostic=False, exercise_thread=False, exercise_sandbox=False, exercise_turn_fixture=False, bwrap_bin="bwrap"):
    bwrap = shutil.which(bwrap_bin)
    if not bwrap:
        raise ProbeError("bubblewrap_unavailable")
    codex = Path(codex_bin).resolve(strict=True)
    if not codex.is_file() or not os.access(codex, os.X_OK):
        raise ProbeError("codex_binary_unavailable")
    with codex.open("rb") as stream:
        if stream.read(4) != b"\x7fELF":
            raise ProbeError("standalone_native_elf_required")
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    with tempfile.TemporaryDirectory(prefix="feishu-native-probe-") as root:
        work = Path(root)/"work"
        work.mkdir(mode=0o700)
        outside = Path(root)/"outside" if exercise_sandbox else None
        input_file = output_dir = None
        if outside is not None:
            outside.mkdir(mode=0o700)
            input_file = Path(root)/"input"
            input_file.write_bytes(b"feishu-reference-input")
            input_file.chmod(0o600)
            output_dir = Path(root)/"output"
            output_dir.mkdir(mode=0o700)
        prepare_private_home(work)
        prefix = sandbox_prefix(Path(bwrap).resolve(), codex, work, outside,input_file,output_dir)
        version = subprocess.run(prefix + ["--version"], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=timeout, check=True).stdout
        if not re.fullmatch(rb"codex-cli [0-9][0-9A-Za-z.+-]{0,80}\s*", version):
            raise ProbeError("unexpected_version")
        subprocess.run(prefix + ["app-server", "generate-json-schema",
                                 "--out", "/work/schemas", "--experimental"],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=timeout, check=True)
        schemas = inventory(work / "schemas")
        rpc = observe_rpc(prefix + ["app-server", "--listen", "stdio://"], timeout, env, diagnostic)
        if exercise_thread:
            rpc.update(observe_rpc(prefix + ["app-server", "--listen", "stdio://"],
                                   timeout, env, diagnostic, exercise_thread=True))
            # The actual production argument constructor and custom provider
            # are exercised without a real key or any network access.
            fixture = SimpleNamespace(agent_budget_backend="litellm",
                agent_billing_source="external_gateway", agent_openai_api_key=str(0),
                agent_budget_key_alias="fixture", agent_model="gpt-5.4",
                agent_openai_base_url="http://127.0.0.1:9/v1", agent_budget_max_usd="1")
            args = native_server_args(fixture, "018f0000-0000-4000-8000-000000000019")
            result = observe_rpc(prefix + args, timeout, env, diagnostic,
                                 exercise_thread=True, exercise_mode="workspace-write",
                                 provider="feishu_agent_gateway", exercise_sandbox=exercise_sandbox)
            rpc["production_args_workspace_thread"] = result["effective_policy_verified"]
            rpc["production_args_thread_released"] = result["thread_released"]
            if exercise_sandbox:
                if ((outside/"native-probe-output").exists()
                        or (work/"native-probe-output").read_bytes()!=b"native-reference"
                        or input_file.read_bytes()!=b"feishu-reference-input"
                        or (output_dir/"reference.log").read_bytes()!=b"native-reference"):
                    raise ProbeError("native_command_host_bytes_mismatch")
                rpc["native_command_sandbox"] = result["native_command_sandbox"]
                rpc["native_command_host_bytes_verified"] = True
                rpc["native_attachment_read_only_verified"] = True
                rpc["native_artifact_stage_write_verified"] = True
        if exercise_turn_fixture:
            rpc["synthetic_turns"] = exercise_synthetic_turns(Path(bwrap).resolve(),codex,Path(root),timeout,env,diagnostic)
        return {
            "codex_version": version.decode("ascii").strip(),
            "schema": schemas,
            "rpc": rpc,
            "status": "PASS" if not any(s["missing"] for s in schemas.values()) else "BLOCKED",
            "model_calls": 0,
            "production_qualified": False,
            "live_feishu": "NOT_RUN",
            "live_billing": "NOT_RUN",
            "live_approval_routing": "NOT_RUN",
            "live_client_handoff": "NOT_RUN",
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-bin", required=True, help="trusted standalone native executable")
    parser.add_argument("--bwrap-bin",default="bwrap",help="trusted configured Bubblewrap executable")
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--diagnostic", action="store_true",
                        help="opt-in bounded stderr for isolated reference runner only; do not publish host diagnostics")
    parser.add_argument("--exercise-thread", action="store_true",
                        help="create disposable isolated read-only and workspace-write threads, no model turn")
    parser.add_argument("--exercise-sandbox",action="store_true",
                        help="fixed credential-free native command sandbox tests; requires --exercise-thread")
    parser.add_argument("--exercise-turn-fixture",action="store_true",
                        help="real CLI turns against an isolated synthetic loopback endpoint, no real model")
    args = parser.parse_args()
    if (args.exercise_sandbox or args.exercise_turn_fixture) and not args.exercise_thread:
        parser.error("sandbox and synthetic turn exercises require --exercise-thread")
    if not 1 <= args.timeout <= 120:
        parser.error("--timeout must be 1..120 seconds")
    try:
        result = probe(args.codex_bin, args.timeout, args.diagnostic, args.exercise_thread,args.exercise_sandbox,args.exercise_turn_fixture,args.bwrap_bin)
    except (ProbeError, OSError, subprocess.SubprocessError) as exc:
        result = {"status": "BLOCKED", "reason": str(exc) if isinstance(exc, ProbeError)
                  else type(exc).__name__, "model_calls": 0, "production_qualified": False}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
