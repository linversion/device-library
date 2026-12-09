"""JSON CLI. Credentials are files, never command line token values."""
import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from .client import Fault, call, production_runtime, read_credential, secure_write


_PARENT_WRAPPERS = {
    "ash", "bash", "busybox", "csh", "dash", "doas", "env", "fish", "gmake",
    "ionice", "ksh", "make", "nice", "nohup", "nu", "nushell", "parallel",
    "powershell", "pwsh", "sh", "sudo", "tcsh", "timeout", "gtimeout", "xargs",
    "zsh", "setsid", "stdbuf", "unbuffer", "taskset", "chronic", "just", "ninja",
}
_PARENT_INTERPRETERS = (
    r"python(?:\d+(?:\.\d+)*)?", r"pypy(?:\d+(?:\.\d+)*)?", r"node(?:js)?",
    r"ruby(?:\d+(?:\.\d+)*)?", r"perl(?:\d+(?:\.\d+)*)?", r"php(?:\d+(?:\.\d+)*)?",
    r"lua(?:\d+(?:\.\d+)*)?", r"javaw?", r"rscript", r"osascript", r"swift",
)


def _is_parent_wrapper(name):
    executable = Path(name).name.casefold()
    return executable in _PARENT_WRAPPERS or any(
        re.fullmatch(pattern, executable) for pattern in _PARENT_INTERPRETERS
    )


def _automatic_owner_pid():
    from . import process

    current_pid = os.getpid()
    seen = {current_pid}
    for _ in range(128):
        try:
            parent_pid, parent_name = process.parent_process(current_pid)
        except process.ProcessUnknown:
            return None
        if type(parent_pid) is not int or parent_pid <= 1 or parent_pid in seen:
            return None
        seen.add(parent_pid)
        if _is_parent_wrapper(parent_name):
            current_pid = parent_pid
            continue
        try:
            return parent_pid if process.identity(parent_pid) is not None else None
        except process.ProcessUnknown:
            return None
    return None


def _borrow_task(value, session, request_key, device):
    remedy = (
        "Describe what this device borrow is for in a human-readable sentence with --task; "
        "do not use the session ID, request key, or device ID as the purpose."
    )
    if value is None or not value.strip():
        raise Fault("borrow_task_required", details={"remedy": remedy})
    task = value.strip()
    identifiers = {str(item).strip().casefold() for item in (session, request_key, device) if item}
    has_non_ascii_letter = any(char.isalpha() and not char.isascii() for char in task)
    has_sentence_break = any(char.isspace() or char in "!?。！？" for char in task)
    if (not any(char.isalpha() for char in task)
            or task.casefold() in identifiers
            or not (has_sentence_break or has_non_ascii_letter)):
        raise Fault("borrow_task_must_describe_purpose", details={"remedy": remedy})
    return task


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--json", action="store_true", help="all output is JSON (accepted for compatibility)")
    p.add_argument("--test-runtime", help="isolated fake-only endpoint; requires test manifest")
    p.add_argument("--credential-file",
                   help="path to your private credential file (one per borrower); the credential is the file, never a command-line token")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve",
                       help="(operator) run the lending coordinator service in the foreground; --init creates the first ledger")
    s.add_argument("--data-dir", default=str(Path.home()/".local/share/device-library"),
                   help="ledger data directory (default: %(default)s)")
    s.add_argument("--init", action="store_true", help="explicitly create first ledger")
    s.add_argument("--fake-fixture", help="requires --test-runtime; never invokes Android tools")
    s.add_argument("--emulator-capacity", type=int, default=None, metavar="N",
                   help="validated host capacity: maximum simultaneous emulator instances counted by claims "
                        "(1-64; persisted in the ledger; default 3 when unset)")
    b = sub.add_parser("borrow", formatter_class=argparse.RawDescriptionHelpFormatter,
                       help="borrow one Android device: queues or activates a 30-minute lease granting direct sim-use/adb access via an explicit selector",
                       epilog="""standard three-step flow:
  device-library --credential-file ./my-loan.credential borrow \\
      --kind emulator --borrower alice --session run-42 \\
      --task "Run checkout flow regression tests." --request-key checkout-device --wait 60
  # ... operate the device directly with sim-use or adb using the granted selector ...
  device-library --credential-file ./my-loan.credential return LEASE_ID --stopped

--stopped attests that all direct actions and streams stopped and completes
the return handoff acknowledgement in one step.
When --owner-pid is omitted, the CLI walks this command's parent chain, skips
shells, interpreters, and command wrappers, then uses the first parent whose
process identity is verifiably alive. It fails if no such session process exists;
it never falls back to this short-lived command process.""")
    b.add_argument("--kind", choices=["physical","emulator","any"], required=True,
                   help="kind of device to borrow (a request borrows exactly one device)")
    b.add_argument("--borrower", required=True, help="your borrower identity label (attribution, not authentication)")
    b.add_argument("--session", required=True,
                   help="stable session ID; reuse it with the same key and credential file to retrieve your request")
    b.add_argument("--request-key", required=True,
                   help="idempotency key: retry the identical request to retrieve it; use a fresh key for a new loan")
    b.add_argument("--task", help="human-readable sentence describing this borrow (required)")
    b.add_argument("--owner-pid", type=int,
                   help="explicit stable task/session PID; exit ends loan (default: find a verifiable session parent)")
    b.add_argument("--device", help="request a specific registered device ID")
    b.add_argument("--requires", action="append", default=[], metavar="KEY=VALUE",
                   help="capability constraint, repeatable, e.g. --requires api=35")
    b.add_argument("--wait", type=float, default=0, help="seconds to poll; timeout leaves request queued")
    b.add_argument("--queue-timeout", type=float, default=3600,
                   help="seconds the request may stay queued before expiring (default: %(default)s)")
    for name in ("request","lease","handoff","operation"):
        s = sub.add_parser(name, help={
            "request": "inspect (show) or cancel a borrow request you made, or find it again by borrower/session/request-key after losing its ID",
            "lease": "inspect your lease (show) or explicitly extend a still-active one (renew; two-hour continuous maximum)",
            "handoff": "acknowledge a coordinator handoff after pausing or stopping all direct device actions",
            "operation": "(operator) inspect (show) or attest an ended (end) coordinator operation"}[name])
        s.add_argument("verb", choices={"request":["show","cancel","find"],"lease":["show","renew"],"handoff":["acknowledge"],"operation":["show","end"]}[name],
                       help="action to perform on the record")
        s.add_argument("id", nargs="?" if name == "request" else None,
                       help="ID of the request, lease, handoff or operation (not used with request find)")
        if name == "request":
            s.add_argument("--borrower", help="find: your borrower identity label used at borrow time")
            s.add_argument("--session", help="find: your session ID used at borrow time")
            s.add_argument("--request-key", help="find: your idempotency request key used at borrow time")
        if name == "handoff":
            s.add_argument("--state", choices=["paused","stopped"], required=True,
                           help="paused: direct actions paused for recovery; stopped: all direct actions and streams stopped")
        if name == "operation":
            s.add_argument("--reason", help="required for 'end': why the operator verified this operation ended")
            s.add_argument("--old-client-stopped", action="store_true",
                           help="required for 'end' on running or current-fence operations")
    s = sub.add_parser("cancel", help="(operator) cancel a queued borrow request by ID")
    s.add_argument("id", help="request ID to cancel")
    s = sub.add_parser("return",
                       help="return a borrowed device; --stopped attests all direct actions stopped and completes the return handoff")
    s.add_argument("id", help="lease ID to return")
    s.add_argument("--reason", default="borrower_return", help="why the device is returned (default: %(default)s)")
    s.add_argument("--stopped", action="store_true", help="attest all direct actions and streams stopped; acknowledge the return handoff")
    s.add_argument("--wait", type=float, default=0, help="seconds to wait for closure after --stopped")
    s = sub.add_parser("recover",
                       help="request a narrowly scoped recovery on your leased device, then acknowledge the resulting handoff")
    s.add_argument("id", help="lease ID to recover")
    s.add_argument("--kind", choices=["wake","close-system-anr"], required=True,
                   help="wake: dismiss keyguard (physical); close-system-anr: dismiss a system ANR dialog (emulator)")
    s = sub.add_parser("devices",
                       help="list registered devices and their state; operator-only verbs register/retire/delete manage registrations")
    s.add_argument("verb", choices=["list","register","retire","delete"],
                   help="list is borrower-safe; register/retire/delete are operator-only")
    s.add_argument("id", nargs="?", help="device ID (required for retire/delete)")
    s.add_argument("--reason", help="why; required for retire")
    s.add_argument("--old-client-stopped", action="store_true",
                   help="operator attests all old direct actions stopped (retire)")
    s.add_argument("--kind", choices=["physical","emulator"], help="device kind (register)")
    s.add_argument("--alias", help="human-readable registration alias (register)")
    s.add_argument("--spec-file", help="JSON stable identity/policy; see docs/operator.md")
    for name in ("history","watch","audit"):
        s = sub.add_parser(name, help={
            "history": "(operator) read the event log, optionally filtered by --device/--lease/--task",
            "watch": "(operator) print ledger events; --follow keeps streaming new ones",
            "audit": "(operator) export audit events as a JSON envelope (audit export)"}[name])
        if name == "audit":
            s.add_argument("verb", choices=["export"], help="export (only verb)")
        s.add_argument("--after", type=int, default=0, help="paginate from this event sequence number")
        s.add_argument("--device", help="filter by device ID")
        s.add_argument("--lease", help="filter by lease ID")
        s.add_argument("--task", help="filter by task label")
        if name == "watch":
            s.add_argument("--follow", action="store_true", help="keep polling and print new events")
    s = sub.add_parser("reconcile",
                       help="(operator) release device quarantine after verifying old borrowers and coordinator operations ended")
    s.add_argument("--device", required=True, help="device ID to reconcile")
    s.add_argument("--reason", required=True, help="why you attest; a reason alone only records an observation")
    s.add_argument("--old-client-stopped", action="store_true", help="operator attests ALL old direct actions stopped")
    s.add_argument("--old-operations-ended", action="store_true", help="operator verified old coordinator subprocesses ended")
    s = sub.add_parser("backup", help="(operator) write a consistent SQLite backup of the ledger; refuses overwrite")
    s.add_argument("path", help="destination file for the backup")
    s = sub.add_parser("restore", help="(operator) offline-restore the ledger from a backup; requires the operator credential")
    s.add_argument("path", help="backup file to restore from")
    s.add_argument("--data-dir", required=True, help="data directory to restore into")
    sub.add_parser("retention", help="(operator) delete expired metadata per the 180-day/7-day retention policy")
    sub.add_parser("doctor", help="check service health, ledger freshness and support status without contacting or repairing devices")
    sub.add_parser("shutdown", help="(operator) stop the running coordinator service")
    return p


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        if a.command == "serve":
            from .server import Server
            server = Server(a.data_dir, initialize=a.init, test_runtime=a.test_runtime, fixture=a.fake_fixture,
                            capacity=a.emulator_capacity)
            import signal
            def stop(signum, frame):
                server.running = False
            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            server.serve()
            return 0
        if a.test_runtime:
            manifest = Path(a.test_runtime)/"library.json"
            if not manifest.exists() or not json.loads(manifest.read_text()).get("test"):
                raise Fault("test_endpoint_requires_fake_manifest", 6)
        if a.command == "restore":
            from .server import restore
            # Restore is offline and authorized by possession of operator credential.
            expected = (Path(a.test_runtime) if a.test_runtime else production_runtime())/"operator.credential"
            import hmac
            if not a.credential_file or not hmac.compare_digest(read_credential(a.credential_file), read_credential(expected)):
                raise Fault("operator_credential_required", 4)
            result = {"schema_version": 1, "ok": True, "result": restore(a.data_dir, a.path, runtime=a.test_runtime)}
        else:
            command, args = a.command, {}
            token = read_credential(a.credential_file) if a.credential_file and Path(a.credential_file).exists() else ""
            if command == "return" and (not math.isfinite(a.wait) or a.wait < 0 or a.wait > 86400):
                raise Fault("invalid_wait")
            if command == "return" and a.wait and not a.stopped:
                raise Fault("return_wait_requires_stopped_attestation")
            if command == "borrow":
                task = _borrow_task(a.task, a.session, a.request_key, a.device)
                owner_pid = a.owner_pid
                if owner_pid is None:
                    owner_pid = _automatic_owner_pid()
                    if owner_pid is None:
                        raise Fault("borrow_session_process_unavailable", details={
                            "remedy": "No provable session process was found in this command's parent chain. "
                                      "Pass --owner-pid with a stable session process PID that outlives device actions."})
                elif owner_pid <= 1:
                    raise Fault("borrow_requires_owner_pid", details={
                        "remedy": "Pass --owner-pid with the stable task/session process PID supplied by your runtime; it must outlive short shells and all device actions."})
                if not math.isfinite(a.wait) or a.wait < 0 or a.wait > 86400:
                    raise Fault("invalid_wait")
                if not a.credential_file:
                    raise Fault("borrow_requires_credential_file")
                # Create before contacting server: disconnect cannot lose the lease token.
                if not token:
                    import secrets
                    secure_write(a.credential_file, secrets.token_urlsafe(32))
                    token = read_credential(a.credential_file)
                requires = {}
                for entry in a.requires:
                    k, v = entry.split("=", 1); requires[k] = v
                args = {"borrower":a.borrower,"session":a.session,"key":a.request_key,"owner_pid":owner_pid,
                        "body":{"kind":a.kind,"task":task,"device":a.device,"requires":requires,"queue_timeout":a.queue_timeout}}
            elif command in ("request","lease","handoff","operation"):
                if command == "request" and a.verb == "find":
                    if a.id is not None or not (a.borrower and a.session and a.request_key):
                        raise Fault("request_find_requires_borrower_session_request_key", details={
                            "remedy": "Use: request find --borrower NAME --session ID --request-key KEY with your own credential file."})
                    command = "find_request"
                    args = {"borrower": a.borrower, "session": a.session, "key": a.request_key}
                else:
                    if command == "request" and a.id is None:
                        raise Fault("request_id_required")
                    command = {("request","cancel"):"cancel",("lease","renew"):"renew",("handoff","acknowledge"):"acknowledge",("operation","end"):"operation_end"}.get((command,a.verb),command)
                    args = {"id":a.id}
                    if command == "acknowledge": args["state"] = a.state
                    if command == "operation_end":
                        if not a.reason:
                            raise Fault("operation_end_reason_required")
                        args["reason"] = a.reason
                        args["stopped"] = a.old_client_stopped
            elif command in ("cancel","return","recover"):
                args = {"id":a.id}
                if command == "return": args["reason"] = a.reason
                if command == "recover": args["kind"] = a.kind
            elif command == "devices" and a.verb == "delete":
                if not a.id:
                    raise Fault("deletion_requires_id")
                command = "delete"
                args = {"id":a.id}
            elif command == "devices" and a.verb == "retire":
                if not a.id or not a.reason:
                    raise Fault("retirement_requires_id_reason")
                command = "retire"
                args = {"id":a.id,"reason":a.reason,"stopped":a.old_client_stopped}
            elif command == "devices" and a.verb == "register":
                if not a.spec_file or not a.kind or not a.alias:
                    raise Fault("registration_requires_kind_alias_spec")
                command = "register"
                args = {"kind":a.kind,"alias":a.alias,"spec":json.loads(Path(a.spec_file).read_text())}
            elif command in ("history","watch","audit"):
                args = {"after":a.after,"device":a.device,"lease":a.lease,"task":a.task}
            elif command == "reconcile":
                args = {"device":a.device,"reason":a.reason,"stopped":a.old_client_stopped,"operations_ended":a.old_operations_ended}
            elif command == "backup": args = {"path":a.path}
            result = call(command, args, token, a.test_runtime)
            if a.command == "return" and result.get("ok"):
                handoff = result["result"]
                if handoff.get("state") == "awaiting_stop" and not a.stopped:
                    handoff["next_action"] = {"command": "handoff acknowledge", "handoff_id": handoff["id"],
                                              "state": "stopped", "requires": "Stop all direct actions and streams before acknowledging"}
                if a.stopped and handoff.get("state") in ("awaiting_stop", "acknowledged"):
                    result = call("acknowledge", {"id": handoff["id"], "state": "stopped"}, token, a.test_runtime)
                if a.stopped and result.get("ok") and result["result"].get("state") in ("returning", "in_progress"):
                    deadline = time.monotonic() + a.wait
                    while time.monotonic() < deadline:
                        time.sleep(min(.2, max(0, deadline-time.monotonic())))
                        result = call("lease", {"id": a.id}, token, a.test_runtime)
                        if not result.get("ok") or result["result"].get("state") != "returning":
                            break
            if a.command == "borrow" and result.get("ok"):
                deadline = time.monotonic()+max(0,a.wait)
                while result["result"]["state"] in ("queued","preparing") and time.monotonic() < deadline:
                    time.sleep(min(.2,max(0,deadline-time.monotonic())))
                    result = call("request", {"id":result["result"]["id"]}, token, a.test_runtime)
                    if not result.get("ok"): break
            if a.command == "watch" and a.follow:
                while True:
                    print(json.dumps(result), flush=True)
                    if not result.get("ok"): return result.get("exit_code", 6)
                    events = result["result"]["events"]
                    if events: args["after"] = events[-1]["seq"]
                    time.sleep(1)
                    result = call("watch", args, token, a.test_runtime)
        print(json.dumps(result))
        if not result.get("ok"): return result.get("exit_code", 2)
        state = result.get("result", {}).get("state")
        if a.command in ("borrow", "request", "lease"):
            if state in ("expired", "fenced"):
                return 4
            if state in ("revoked", "failed") or (a.command == "borrow" and state in ("closed", "cancelled", "timed_out")):
                return 5
        if a.command == "return" and state in ("revoked", "expired"):
            return 5
        return 3 if state in ("queued","preparing","timed_out","awaiting_stop","acknowledged","returning","recovering","in_progress") else 5 if state == "quarantined" else 0
    except Fault as exc:
        response = {"schema_version":1,"ok":False,"reason":exc.reason,"exit_code":exc.code}
        if exc.details is not None:
            response["details"] = exc.details
        print(json.dumps(response))
        return exc.code
    except sqlite3.Error:
        print(json.dumps({"schema_version":1,"ok":False,"reason":"ledger_unwritable_or_corrupt","exit_code":6}))
        return 6
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"schema_version":1,"ok":False,"reason":"invalid_input_or_io_failure","detail":type(exc).__name__,"exit_code":2}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
