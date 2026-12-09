import json
import socket
import sqlite3
import sys
from pathlib import Path

SQL = Path(__file__).with_name("devices.sql").read_text()


def read_devices(db):
    devices = []
    for row in db.execute(SQL):
        device = dict(row)
        for key in ("spec", "observation"):
            device[key] = json.loads(device[key])
        device["attention"] = None
        devices.append(device)
    return devices


def python_minimal(directory):
    ctx = json.loads((directory / "prototype.json").read_text())
    db = sqlite3.connect(f"file:{directory}/ledger.sqlite3?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(directory / "coordinator.sock"))
        listener.listen()
        while True:
            conn, _ = listener.accept()
            with conn:
                request = json.loads(conn.makefile("rb").readline())
                assert request["command"] == "devices"
                devices = read_devices(db)
                result = dict(devices=devices, claims=[], inventory_complete=ctx["complete"])
                reply = dict(ok=True, schema_version=1, library_id=ctx["library_id"], epoch=ctx["epoch"], result=result)
                conn.sendall(json.dumps(reply).encode() + b"\n")


if __name__ == "__main__":
    python_minimal(Path(sys.argv[1]))
