"""Send a JSON line to an isolated coordinator started by a test."""
import json
import socket


def rpc(runtime, command, args=None, credential=""):
    request = {"command": command, "args": args or {}, "credential": credential}
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(str(runtime / "coordinator.sock"))
        sock.sendall(json.dumps(request).encode() + b"\n")
        with sock.makefile("rb") as stream:
            return json.loads(stream.readline())
