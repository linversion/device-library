"""Skip remote setup, reopen it from the menu bar and borrow a running remote AVD."""
import argparse
import json
from pathlib import Path
import socket
import tempfile
import os
import time

from release_acceptance import Acceptance, exclusive_pool, require, run, wait


def exercise(t, baseline):
    spec = baseline["spec"]
    run("open", "-n", "--env", f"HOME={t.home}", "--env", f"PATH={t.env['PATH']}", t.app, env=t.env)
    icon = wait(lambda: t.pid("DeviceLibraryStatusItem"), "Status item")
    t.ui = wait(lambda: t.pid("DeviceLibraryMenuBar --setup"), "First setup")
    wait(lambda: "Add remote Mac" in t.tree() or "添加远程 Mac" in t.tree(), "Optional remote entry")
    marker = t.runtime / "setup-complete"
    wait(lambda: marker.exists() or t.press("Done", "完成"), "Skip remote setup")
    wait(lambda: marker.exists() and not t.pid("DeviceLibraryMenuBar --setup"), "First setup closed")
    require(not t.devices(), "Expected empty ledger")
    def open_from_panel():
        setup = t.pid("DeviceLibraryMenuBar --setup")
        if setup:
            return setup
        panel = t.pid("DeviceLibraryMenuBar --panel")
        if panel:
            t.ui = panel
            t.press("Add devices", "添加设备")
        else:
            run(t.ax, icon, "icon", check=False)
        time.sleep(.6)
        return t.pid("DeviceLibraryMenuBar --setup")
    t.ui = wait(open_from_panel, "Open setup from menu bar")
    wait(lambda: t.press("Add remote Mac", "添加远程 Mac"), "Remote wizard")
    wait(lambda: run(t.ax, t.ui, "input:" + spec["ssh_target"], check=False).returncode == 0,
         "Enter remote host in wizard")
    wait(lambda: t.press("Check host", "检查主机"), "Inspect host")
    wait(lambda: spec["host_identity"] in t.tree(), "Match independently registered fingerprint")
    wait(lambda: t.press("Trust and connect", "信任并连接"), "Confirm host")
    wait(lambda: spec["avd_name"] in t.tree(), "Verified remote AVD in catalog", 55)
    wait(lambda: t.press("add-remote-" + spec["avd_name"]), "Add selected AVD")
    wait(lambda: len(t.devices()) == 1, "New GUI registration")
    device = t.devices()[0]
    require(device["spec"]["avd_identity"] == spec["avd_identity"], "AVD storage changed")
    print("Skipped first-run enrollment, reopened from menu bar and registered", device["alias"], flush=True)
    original = t.identity()

    def observation():
        d = t.devices()[0]
        obs = d.get("observation") or {}
        if d["state"] == "available" and obs.get("online") and obs.get("trusted"):
            return d
    before = wait(observation, "Initial verified observation")
    birth = before["observation"]["instance_birth"]
    lease, credential = t.borrow(device, "remote", os.getpid())
    try:
        selector = t.rpc(["lease", "show", lease], credential)["result"]["selector"]
        require(selector["instance_birth"] == birth, "Lease bound to different instance")
    finally:
        t.give_back(lease, credential)
    for key in ("serial", "adb_server_socket"):
        port = int(selector[key].rsplit(":", 1)[1])
        with socket.socket() as sock:
            require(sock.connect_ex(("127.0.0.1", port)) != 0, "Lease endpoint still open")

    # Stable observations do not advance the ledger timestamp. Request a live SSH probe.
    catalog = t.rpc(["remote-discover", spec["ssh_target"], spec["host_key"]])["result"]["devices"]
    require(any(row["spec"]["avd_identity"] == spec["avd_identity"] and row["instance_birth"] == birth
                for row in catalog), "Original emulator instance absent from fresh remote probe")
    require(observation(), "Returned remote emulator unavailable")
    require(original == t.identity(), "Coordinator restarted")
    print("Lease closed, dedicated endpoints closed, fresh remote instance before/after:", birth, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dmg", type=Path)
    parser.add_argument("--alias", default="Android_13_Light")
    args = parser.parse_args()
    installed = Path.home() / ".local/bin/device-library"
    devices = json.loads(run(installed, "devices", "list").stdout)["result"]["devices"]
    matches = [d for d in devices if d["kind"] == "remote-emulator" and d["alias"] == args.alias
               and d["state"] == "available" and (d.get("observation") or {}).get("online")]
    require(len(matches) == 1, "Expected one available remote baseline")
    with tempfile.TemporaryDirectory() as scratch:
        ax = Path(scratch) / "axwindow"
        run("clang", "-fobjc-arc", "-framework", "Cocoa", "-framework", "ApplicationServices",
            Path(__file__).with_name("axwindow.m"), "-o", ax)
        home = Path(tempfile.mkdtemp(prefix="dlclean-", dir="/tmp")).resolve()
        print("Fresh HOME", home, flush=True)
        t = Acceptance(home, ax)
        # The borrower already has Android Platform-Tools; use the real SDK for the dedicated server.
        sdk = home / "Library/Android/sdk"
        sdk.parent.mkdir(parents=True)
        sdk.symlink_to(Path.home() / "Library/Android/sdk")
        mount = Path(scratch) / "mount"
        mount.mkdir()
        run("hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", mount, args.dmg)
        try:
            run("ditto", mount / t.app.name, t.app)
        finally:
            run("hdiutil", "detach", mount)
        run("codesign", "--verify", "--deep", "--strict", t.app)
        with exclusive_pool():
            try:
                exercise(t, matches[0])
            finally:
                t.close()


if __name__ == "__main__":
    main()
