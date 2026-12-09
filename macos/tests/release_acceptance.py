"""Exercise the published DMG using an isolated HOME and the host's Android SDK."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time

RELEASE_SHA256 = "a3fa98b38871457f090ef90aa91d35d9c67cc05e2fb36f42cd45eeac4a1e53eb"
DOMAIN = f"gui/{os.getuid()}"
LEGACY = "com.device-library.coordinator"
PACKAGED = "org.devicelibrary.coordinator"
AVD = "SetupPreview_API35"


def run(*args, check=True, env=None, timeout=30):
    return subprocess.run(list(map(str, args)), text=True, capture_output=True,
                          env=env, timeout=timeout, check=check)


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def wait(check, description, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.35)
    raise TimeoutError(description)


def idle(db):
    checks = {
        "leases": "state != 'closed'",
        "requests": "state IN ('queued','preparing')",
        "operations": "state IN ('prepared','running','waiting','unknown')",
    }
    return all(not db.execute(f"SELECT 1 FROM {table} WHERE {where} LIMIT 1").fetchone()
               for table, where in checks.items())


def loaded(label):
    return run("launchctl", "print", f"{DOMAIN}/{label}", check=False).returncode == 0


@contextmanager
def exclusive_pool():
    home = Path.home()
    runtime = home / ".device-library-runtime"
    labels = [label for label in (LEGACY, PACKAGED) if loaded(label)]
    if not labels:
        require(not (runtime / "coordinator.sock").exists(), "Unmanaged coordinator socket exists")
        yield
        return
    require(len(labels) == 1, "Ambiguous installed coordinators")
    label = labels[0]
    plist = home / f"Library/LaunchAgents/{label}.plist"
    cli = home / ".local/bin/device-library"
    require(plist.is_file() and cli.is_file(), "Missing installed LaunchAgent or CLI for restoration")
    data = Path(json.loads((runtime / "library.json").read_text())["data_dir"])
    db = sqlite3.connect((data / "ledger.sqlite3").as_uri() + "?mode=rw", uri=True)
    paused = False
    try:
        db.execute("BEGIN IMMEDIATE")
        require(idle(db), "Installed pool is busy")
        run("launchctl", "bootout", f"{DOMAIN}/{label}")
        paused = True
        db.rollback()
        require(idle(db), "Pool changed during handover")
        print("Installed coordinator paused while idle", flush=True)
        yield
    finally:
        db.close()
        if paused:
            run("launchctl", "bootstrap", DOMAIN, plist)
            wait(lambda: run(cli, "doctor", check=False).returncode == 0, "Restore installed coordinator")
            print("Installed coordinator restored", flush=True)


class Acceptance:
    def __init__(self, home, tool):
        self.home = home
        self.ax = tool
        self.app = home / "Applications/Device Library.app"
        self.cli = home / ".local/bin/device-library"
        self.runtime = home / ".device-library-runtime"
        self.env = dict(os.environ, HOME=str(home), PATH="/usr/bin:/bin:/usr/sbin:/sbin")
        for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_AVD_HOME", "ANDROID_USER_HOME",
                    "DEVICE_LIBRARY_CLI", "DEVICE_LIBRARY_OPERATOR_CREDENTIAL", "ADB_SERVER_SOCKET"):
            self.env.pop(key, None)
        self.ui = None

    def pid(self, command):
        prefix = str(self.app / "Contents/MacOS" / command)
        for row in run("ps", "-axww", "-o", "pid=,command=").stdout.splitlines():
            pid, _, cmd = row.strip().partition(" ")
            if cmd.startswith("/tmp/"):
                cmd = "/private" + cmd
            if cmd == prefix or cmd.startswith(prefix + " "):
                return int(pid)
        return None

    def rpc(self, args, credential=None, timeout=50):
        auth = ["--credential-file", credential] if credential else []
        reply = json.loads(run(self.cli, *auth, *args, env=self.env, check=False, timeout=timeout).stdout)
        require(reply.get("ok"), f"{args[0]}: {reply.get('reason')}")
        return reply

    def devices(self):
        return [d for d in self.rpc(["devices", "list"])["result"]["devices"] if d["state"] != "retired"]

    def identity(self):
        pid = self.pid("device-library serve")
        require(pid, "Test coordinator missing")
        return pid, run("ps", "-p", pid, "-o", "lstart=").stdout.strip(), self.rpc(["menu-status"])["epoch"]

    def tree(self):
        return run(self.ax, self.ui, "list").stdout

    def press(self, *labels):
        return any(run(self.ax, self.ui, label, check=False).returncode == 0 for label in labels)

    def setup(self, phone):
        run("open", "-n", "--env", f"HOME={self.home}", "--env", f"PATH={self.env['PATH']}",
            self.app, env=self.env)
        self.ui = wait(lambda: self.pid("DeviceLibraryMenuBar --setup"), "First-run setup window")
        wait(lambda: all(s in self.tree() for s in (phone, AVD)), "Discover phone and AVD")
        require(not self.devices(), "Expected empty device library")
        original = self.identity()
        print("Initial coordinator", original, flush=True)
        if not shutil.which("android", path=f"{self.home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"):
            wait(lambda: self.press("Download Android CLI from Google", "从 Google 下载 Android CLI"),
                 "Download Android CLI")
            wait(lambda: (self.home / ".local/bin/android").is_file(), "Android CLI download", 90)
        for count in (1, 2):
            wait(lambda: self.press("Add", "添加"), "Click Add")
            wait(lambda: len(self.devices()) == count, "Registration in ledger")
            wait(lambda: max(self.tree().count("已添加"), self.tree().count("Added")) >= count,
                 "Registration shown in window")
        require({(d["kind"], d["alias"]) for d in self.devices()} ==
                {("physical", phone), ("emulator", AVD)}, "Unexpected registered devices")
        marker = self.runtime / "setup-complete"
        require(not marker.exists(), "Stale completion marker")
        tree = self.tree()
        label = next(label for label in ("完成", "Done") if label in tree)
        # The setup process may exit before AXPress can deliver its reply.
        run(self.ax, self.ui, label, check=False)
        wait(lambda: marker.is_file() and self.pid("DeviceLibraryMenuBar --setup") is None,
             "New completion marker and setup process exit")
        require(self.identity() == original, "Coordinator changed during setup")
        print("Both registrations added in the GUI; Done confirmed", flush=True)
        return original

    def borrow(self, device, key, owner):
        cred = self.home / (device["kind"] + ".credential")
        req = self.rpc(["borrow", "--kind", device["kind"], "--device", device["id"],
                        "--session", self.home.name, "--request-key", key, "--borrower", "preview-acceptance",
                        "--task", "Verify the first install and return flow.", "--owner-pid", owner,
                        "--wait", "155", "--queue-timeout", "175"], cred, 200)["result"]
        lease = req.get("lease") or {}
        if not lease.get("usable"):
            if lease.get("id"):
                self.give_back(lease["id"], cred)
            elif req.get("id"):
                self.rpc(["request", "cancel", req["id"]], cred)
            raise RuntimeError(f"{key}: usable lease unavailable")
        return lease["id"], cred

    def give_back(self, lease, cred):
        returned = self.rpc(["return", lease, "--stopped", "--wait", "40"], cred, 60)
        require(returned["result"]["state"] == "closed", "Lease still open")

    def exercise(self, original):
        for device in sorted(self.devices(), key=lambda d: d["kind"], reverse=True):
            lease, cred = self.borrow(device, device["kind"], os.getpid())
            self.give_back(lease, cred)
            require(self.identity() == original, "Coordinator changed during borrow/return")
            print(device["alias"], "borrowed and returned", flush=True)
            if device["kind"] == "emulator":
                # Reclaim the otherwise warm emulator through its lease owner.
                owner = subprocess.Popen(["sleep", "240"])
                try:
                    cleanup, cred = self.borrow(device, "cleanup", owner.pid)
                finally:
                    owner.terminate()
                    owner.wait()
                wait(lambda: self.rpc(["lease", "show", cleanup], cred)["result"]["state"] == "closed",
                     "Owner-exit recovery", 90)
        final = self.identity()
        require(final == original, "Coordinator changed during cleanup")
        with sqlite3.connect(self.home / ".local/share/device-library/ledger.sqlite3") as ledger:
            require(idle(ledger), "Pending leases or work")
        print("Final coordinator", final, "— all leases closed", flush=True)

    def close(self):
        for cmd in ("DeviceLibraryMenuBar --setup", "DeviceLibraryStatusItem"):
            pid = self.pid(cmd)
            if pid:
                run("kill", pid, check=False)
        if loaded(PACKAGED):
            run("launchctl", "bootout", f"{DOMAIN}/{PACKAGED}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dmg", type=Path)
    parser.add_argument("--sha256", default=RELEASE_SHA256)
    parser.add_argument("--sdk", type=Path, default=Path.home() / "Library/Android/sdk")
    parser.add_argument("--avd-config", type=Path, required=True, help="Existing AVD config.ini")
    parser.add_argument("--phone", default="Pixel 7", help="Expected USB phone model")
    parser.add_argument("--preflight", action="store_true", help="Check inputs, DMG and helper build only")
    args = parser.parse_args()
    require(hashlib.sha256(args.dmg.read_bytes()).hexdigest() == args.sha256, "DMG SHA-256 mismatch")
    require((args.sdk / "platform-tools/adb").is_file() and (args.sdk / "emulator/emulator").is_file(),
            "Missing SDK Platform-Tools or Emulator")
    config = args.avd_config.read_text()
    with tempfile.TemporaryDirectory() as scratch:
        tool = Path(scratch) / "axwindow"
        run("clang", "-fobjc-arc", "-framework", "Cocoa", "-framework", "ApplicationServices",
            Path(__file__).with_name("axwindow.m"), "-o", tool)
        run("hdiutil", "verify", args.dmg)
        if args.preflight:
            print("DMG checksum, disk image, Android SDK, AVD config and AX helper build OK")
            return
        home = Path(tempfile.mkdtemp(prefix="dlclean-", dir="/tmp")).resolve()
        print("Fresh HOME", home, flush=True)
        test = Acceptance(home, tool)
        sdk = home / "Library/Android/sdk"
        sdk.parent.mkdir(parents=True)
        sdk.symlink_to(args.sdk.resolve())
        root = home / ".android/avd"
        avd = root / (AVD + ".avd")
        avd.mkdir(parents=True)
        old_name = args.avd_config.parent.stem
        (avd / "config.ini").write_text(config.replace(old_name, AVD))
        (root / (AVD + ".ini")).write_text(f"avd.ini.encoding=UTF-8\npath={avd}\ntarget=android-35\n")
        mount = Path(scratch) / "mounted"
        mount.mkdir()
        run("hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount, args.dmg)
        try:
            run("ditto", mount / test.app.name, test.app)
        finally:
            run("hdiutil", "detach", mount)
        run("codesign", "--verify", "--deep", "--strict", test.app)
        with exclusive_pool():
            try:
                test.exercise(test.setup(args.phone))
            finally:
                test.close()


if __name__ == "__main__":
    main()
