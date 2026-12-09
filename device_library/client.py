"""Unix socket client and shared credential/file conventions."""
import json
import os
from pathlib import Path
import socket
import stat


class Fault(Exception):
    def __init__(self, reason, code=2, *, details=None):
        self.reason, self.code = reason, code
        self.details = details
        super().__init__(reason)


def secure_write(path, value):
    path = Path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(value)
        out.flush()
        os.fsync(out.fileno())


def production_runtime():
    # Fixed independent of cwd, FM_HOME, --data-dir and XDG overrides.
    return Path.home()/".device-library-runtime"


def validate_private(path):
    st = Path(path).lstat()
    if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Fault("unsafe_private_path", 6)


def read_credential(path):
    validate_private(path)
    value = Path(path).read_text().strip()
    if len(value) < 32:
        raise Fault("invalid_credential_file", 4)
    return value


def call(command, args=None, credential="", runtime=None):
    path = (Path(runtime) if runtime else production_runtime())/"coordinator.sock"
    # Serialize before opening the connection: invalid local input is unsent.
    payload = json.dumps({"command": command, "args": args or {}, "credential": credential}).encode()+b"\n"
    sock = None
    sending = False
    stage = "connect"
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(300)
        sock.connect(str(path))
        stage = "send"
        sending = True  # sendall failure can follow a partial or complete write.
        sock.sendall(payload)
        stage = "read"
        with sock.makefile("rb") as stream:
            data = stream.readline(2*1024*1024)
        stage = "decode"
        if not data or not data.endswith(b"\n"):
            raise ValueError("incomplete response")
        response = json.loads(data)
        if not isinstance(response, dict) or type(response.get("ok")) is not bool:
            raise ValueError("invalid response envelope")
        return response
    except (OSError, ValueError) as exc:
        if not sending:
            raise Fault("coordinator_unavailable", 6, details={"command": command, "stage": stage,
                        "request_sent": False, "remedy": "Reconnect and retry; no request was sent."}) from exc
        remedies = {
            "borrow": "Retry the identical borrower/session/request-key and credential to retrieve the original request.",
            "recover": "Retry recover with the same lease/kind to retrieve its pending handoff; if completed, query lease status before starting a new recovery.",
            "acknowledge": "Retry the same handoff/state and credential; continue only after resume_permitted=true.",
            "return": "Retry return for the same lease to retrieve its handoff or closed status.",
            "renew": "Query lease status first; renewal may have committed. Renew again only if still needed.",
        }
        raise Fault("coordinator_disconnected_result_unknown", 7, details={
            "command": command, "args": args or {}, "stage": stage, "request_sent": "possibly",
            "remedy": remedies.get(command, "Query the relevant request/lease/operation before retrying a mutation; its result may have committed.")}) from exc
    finally:
        if sock is not None:
            sock.close()
