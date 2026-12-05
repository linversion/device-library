"""Narrow lifecycle/recovery adapters. No ordinary borrower action gateway."""
import ctypes
import hashlib
import ipaddress
import json
import os
import re
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


class ObservationError(RuntimeError):
    pass


class VerificationError(ObservationError):
    """Commands ended, but an observed postcondition did not pass verification."""


class CredentialPolicyConflict(VerificationError):
    """A secure lock credential is incompatible with the registered wake policy."""
    code = "screen_credential_policy_conflict"
    message = ("lockscreen credential present, conflicting with the "
               "no-credential-wake policy.")
    remedy = ("Remove the credential manually on the device, then retry with a "
              "new request key; or change the device registration policy to one "
              "that supports credentials.")

    def result(self):
        return {"code": self.code, "message": self.message, "remedy": self.remedy,
                "action_taken": False}


class CommandFailure(ObservationError):
    """A command exited nonzero; its process is known to have ended."""


class CommandNotStarted(ObservationError):
    """The host could not start the command process."""


class CommandResultUnknown(ObservationError):
    """The command outcome or child-process lifetime could not be established."""


class StartOutcomeError(ObservationError):
    """Start failure with explicit evidence about the launcher process."""

    def __init__(self, message, *, executed, completed):
        super().__init__(message)
        self.launch_executed = executed
        self.launch_completed = completed


class AndroidAdapter:
    """Fail-closed discovery. Commands always address an explicit target.

    ADB's emulator inventory alone cannot prove a stopped/offline emulator process
    does not exist. A complete host process observation is also required. Unknown
    process formats therefore block starts, rather than claiming spare capacity.
    """
    supports_observation_timeout = True
    supports_readiness_timeout = True
    supports_launch_quiescence_timeout = True
    START_TIMEOUT_SECONDS = 900

    def __init__(self, adb="adb", android="android", runner=None):
        self.adb, self.android = adb, android
        self.runner = runner or self._run

    @staticmethod
    def _run(args, timeout=90, capture_output=True):
        # Commands run in their own process group so a timeout can kill the
        # whole group rather than leave children occupying host capacity.
        try:
            output = subprocess.PIPE if capture_output else subprocess.DEVNULL
            p = subprocess.Popen(args, stdout=output, stderr=output,
                                 text=True, start_new_session=True)
        except OSError as exc:
            raise CommandNotStarted("command could not start: "+Path(args[0]).name) from exc
        try:
            out, _ = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            raise CommandResultUnknown("command result unknown: "+Path(args[0]).name) from exc
        except (subprocess.SubprocessError, OSError) as exc:
            raise CommandResultUnknown("command result unknown: "+Path(args[0]).name) from exc
        finally:
            for stream in (p.stdout, p.stderr):
                if stream is not None:
                    stream.close()
        if p.returncode:
            raise CommandFailure("command failed: " + Path(args[0]).name)
        return out

    def _command(self, args, *, timeout=90, deadline=None):
        if deadline is not None:
            timeout = min(timeout, max(0.01, deadline - time.monotonic()))
        if self.runner == self._run:
            return self._run(args, timeout=timeout)
        return self.runner(args)

    @staticmethod
    def _command_line_console_port(details):
        present = re.findall(r"(?<!\S)-ports?(?=$|[=\s])", details)
        if not present:
            return None
        flags = re.findall(r"(?<!\S)(-ports?)(?:=|\s+)([^\s]*)", details)
        if len(flags) != 1 or len(flags) != len(present):
            raise ObservationError("startup emulator console port cannot be proven")
        flag, value = flags[0]
        value = value.strip("\"'")
        if flag == "-port":
            if not re.fullmatch(r"\d+", value):
                raise ObservationError("startup emulator console port cannot be proven")
            return int(value)
        ports = value.split(",")
        if (not ports or any(not re.fullmatch(r"\d+", item) for item in ports) or
                len(ports) > 2):
            raise ObservationError("startup emulator console port cannot be proven")
        return int(ports[0])

    def _listening_console_ports(self, pid, run):
        output = run(["lsof", "-nP", "-a", "-p", pid,
                      "-iTCP", "-sTCP:LISTEN"])
        ports = set()
        for line in output.splitlines():
            if not re.search(r"\bTCP\b.*\(LISTEN\)", line):
                continue
            match = re.search(r"\bTCP\s+(\S+)\s+\(LISTEN\)", line)
            if not match:
                raise ObservationError("startup emulator console port cannot be proven")
            endpoint = match.group(1)
            if endpoint.startswith("["):
                close = endpoint.find("]")
                if close < 0 or endpoint[close + 1:close + 2] != ":":
                    raise ObservationError("startup emulator console port cannot be proven")
                host, raw_port = endpoint[1:close], endpoint[close + 2:]
            else:
                host, separator, raw_port = endpoint.rpartition(":")
                if not separator:
                    raise ObservationError("startup emulator console port cannot be proven")
            if host == "*":
                continue
            try:
                address = ipaddress.ip_address(host)
                port = int(raw_port)
            except ValueError as exc:
                raise ObservationError("startup emulator console port cannot be proven") from exc
            if not 1 <= port <= 65535:
                raise ObservationError("startup emulator console port cannot be proven")
            if address.is_loopback and port % 2 == 0:
                ports.add(port)
        return ports

    @staticmethod
    def _select_startup_console_port(command_port, listening_ports,
                                     emulator_transports):
        if command_port is not None:
            if command_port not in listening_ports:
                raise ObservationError("startup emulator console port cannot be proven")
            return command_port

        matches = []
        for entry in emulator_transports:
            match = re.fullmatch(r"emulator-(\d+)", entry["serial"] or "")
            if match and int(match.group(1)) in listening_ports:
                matches.append(int(match.group(1)))
        if len(matches) == 1:
            return matches[0]
        if not emulator_transports and 5554 in listening_ports:
            return 5554
        raise ObservationError("startup emulator console port cannot be proven")

    def adb_target(self, serial, *args, timeout=90):
        if not serial or serial.startswith("-"):
            raise ObservationError("invalid explicit serial")
        command = [self.adb, "-s", serial, *args]
        return self._command(command, timeout=timeout)

    def observe(self, devices, timeout=None):
        """Two-level trust: global emulator capacity vs per-device identity.

        Returns capacity_trusted plus per-device errors instead of raising for
        faults that can be attributed to one scope, so a single bad registration
        or an unknown manual emulator never hides healthy unrelated devices.
        A registered AVD whose qemu process is alive but whose adb transport is
        missing or offline is attributed to that one device (marked booting in
        its observation); only unattributable mismatches - foreign processes,
        transports without processes, duplicate instances - degrade global
        capacity trust. Raises only when the raw inventory itself cannot be
        parsed at all.
        """
        deadline = time.monotonic() + timeout if timeout is not None else None

        def run(args):
            return self._command(args, deadline=deadline)

        raw = run([self.adb, "devices", "-l"])
        if not raw.startswith("List of devices attached"):
            raise ObservationError("unrecognized adb inventory")
        transports, emulators, emulator_transports = {}, [], []
        capacity_errors = []
        transport_errors = {}
        for line in raw.splitlines()[1:]:
            if not line.strip():
                continue
            parts = line.split()
            if len(parts) < 2:
                raise ObservationError("incomplete transport inventory")
            serial, status = parts[:2]
            transport = next((p.split(":", 1)[1] for p in parts[2:]
                              if p.startswith("transport_id:")), None)
            entry = {"serial": serial, "transport": transport, "online": status == "device"}
            if serial.startswith("emulator-"):
                if serial in transports:
                    capacity_errors.append("ambiguous emulator transports: " + serial)
                emulator_transports.append(entry)
                # ADB's emulator inventory alone cannot prove a stopped/offline
                # emulator process does not exist; an unreadable emulator
                # transport degrades global capacity trust, never one device.
                if status != "device":
                    transport_errors[serial] = "offline emulator identity unknown: " + serial
                else:
                    try:
                        names = run([self.adb, "-s", serial, "emu", "avd", "name"]).splitlines()
                    except ObservationError as exc:
                        transport_errors[serial] = str(exc)
                    else:
                        if not names or not names[0].strip() or names[0].strip() == "OK":
                            transport_errors[serial] = "emulator AVD identity empty: " + serial
                        else:
                            entry["avd"] = names[0].strip()
                            emulators.append(entry)
            transports[serial] = entry
        # Observe emulator processes, including instances invisible to adb.
        # Match the executable, not arbitrary arguments (agent prompts can
        # contain the word "emulator"). Fetch arguments only for real candidates.
        ps = run(["ps", "-axo", "pid=,comm="])
        processes = []
        for line in ps.splitlines():
            if not line.strip():
                continue
            fields = line.strip().split(maxsplit=1)
            if len(fields) != 2 or not fields[0].isdigit():
                capacity_errors.append("host process inventory malformed")
                break
            pid, executable = fields
            if re.fullmatch(r"qemu-system-[\w-]+|emulator", Path(executable).name):
                details = run(["ps", "eww", "-p", pid, "-o", "command="])
                match = re.search(r"(?:-avd\s+|@)([\w. -]+?)(?=\s+(?:-|[A-Za-z_]\w*=)|$)", details)
                if not match:
                    capacity_errors.append("emulator process identity uncertain: pid " + pid)
                    continue
                name = match.group(1).strip()
                token = re.search(r"(?:^|\s)DEVICE_LIBRARY_LAUNCH_ID=([\w-]+)(?:\s|$)", details)
                try:
                    port = self._command_line_console_port(details)
                    port_error = None
                except ObservationError as exc:
                    port, port_error = None, str(exc)
                processes.append({"pid": pid, "avd": name, "details": details,
                                  "launch_id": token.group(1) if token else None,
                                  "port": port, "port_error": port_error})

        def serial_port(serial):
            match = re.fullmatch(r"emulator-(\d+)", serial or "")
            return int(match.group(1)) if match else None

        def process_root_matches(process, spec):
            root = str(Path(spec["avd_path"]).resolve().parent)
            sdk = str(Path(spec["sdk_root"]).resolve())
            return (bool(re.search(r"(?:^|\s)" + re.escape(sdk) + r"/emulator/(?:emulator|qemu/[^ ]+)", process["details"]))
                    and bool(re.search(r"(?:^|\s)ANDROID_AVD_HOME=" + re.escape(root) + r"(?:\s|$)", process["details"])))

        launch_observations = {}
        booting_pids = set()
        for d in (item for item in devices if item["kind"] == "emulator" and item.get("launch_token")):
            spec = d["spec"]
            named = [p for p in processes if p["avd"] == spec["avd_name"]]
            tagged = [p for p in processes if p["launch_id"] == d["launch_token"]]
            if len(tagged) > 1 or any(p["avd"] != spec["avd_name"] for p in tagged):
                reason = "startup process identity is ambiguous"
                capacity_errors.append(reason)
                launch_observations[d["id"]] = {"trusted": False, "launch_state": "unknown", "reason": reason}
                continue
            if tagged:
                process = tagged[0]
                if len(named) != 1 or named[0]["pid"] != process["pid"]:
                    reason = "duplicate or mismatched startup emulator process"
                    capacity_errors.append(reason)
                    launch_observations[d["id"]] = {"trusted": False, "launch_state": "unknown", "reason": reason}
                    continue
                if not process_root_matches(process, spec):
                    reason = "startup emulator root cannot be proven"
                    capacity_errors.append(reason)
                    launch_observations[d["id"]] = {"trusted": False, "launch_state": "unknown", "reason": reason}
                    continue
                # The launch id already proves which process this borrow started.
                # A console port is only used to attach adb once a transport exists;
                # its absence while booting is not a failure.
                linked = []
                try:
                    listening_ports = self._listening_console_ports(process["pid"], run)
                    console_port = self._select_startup_console_port(
                        process["port"], listening_ports, emulator_transports)
                except (ObservationError, OSError, ValueError):
                    console_port = None
                if console_port is not None:
                    linked = [entry for entry in emulator_transports
                              if serial_port(entry["serial"]) == console_port]
                if len(linked) > 1:
                    reason = "startup emulator console port is ambiguous"
                    capacity_errors.append(reason)
                    launch_observations[d["id"]] = {"trusted": False, "launch_state": "unknown", "reason": reason}
                    continue
                entry = dict(linked[0]) if linked else {"online": False}
                if not linked:
                    # No port match. Offline emulator transports that report no
                    # name yet belong to a booting process, not the whole pool.
                    for item in emulator_transports:
                        if not item.get("online"):
                            transport_errors.pop(item["serial"], None)
                if linked:
                    serial = entry["serial"]
                    transport_error = transport_errors.pop(serial, None)
                    if transport_error:
                        # An unreadable AVD name cannot authorize a readiness probe.
                        entry["online"] = False
                    elif entry.get("online") and entry.get("avd") != spec["avd_name"]:
                        reason = "startup emulator transport name disagrees with process"
                        capacity_errors.append(reason)
                        launch_observations[d["id"]] = {"trusted": False, "launch_state": "unknown", "reason": reason}
                        continue
                if not (linked and linked[0].get("online") and linked[0].get("avd") == spec["avd_name"]):
                    booting_pids.add(process["pid"])
                launch_observations[d["id"]] = {**entry, "trusted": True, "launch_state": "associated",
                                                  "booting": process["pid"] in booting_pids}
            elif named:
                reason = "startup emulator process cannot be tied to this launch"
                capacity_errors.append(reason)
                launch_observations[d["id"]] = {"trusted": False, "launch_state": "unknown", "reason": reason}
            elif any(entry.get("avd") == spec["avd_name"] for entry in transports.values()):
                reason = "startup emulator transport has no attributable process"
                capacity_errors.append(reason)
                launch_observations[d["id"]] = {"trusted": False, "launch_state": "unknown", "reason": reason}
            else:
                launch_observations[d["id"]] = {"online": False, "trusted": True,
                                                  "booting": False, "launch_state": "absent"}

        capacity_errors.extend(transport_errors.values())
        process_avds = [p["avd"] for p in processes if p["pid"] not in booting_pids]
        visible = [e["avd"] for e in emulators]
        # Attribute process/transport mismatches per AVD before any global
        # verdict. A registered AVD whose qemu process lives but whose adb
        # transport is missing or still offline is that one device booting or
        # wedged; it proves nothing about pool capacity, so it never enters
        # capacity_errors. Only unattributable mismatches stay global.
        registered = {d["spec"]["avd_name"] for d in devices if d["kind"] == "emulator"}
        booting = set()
        for name in set(process_avds) | set(visible):
            if process_avds.count(name) > 1 or visible.count(name) > 1:
                capacity_errors.append("process and transport inventories disagree: duplicate emulator instance: " + name)
            elif name not in process_avds:
                capacity_errors.append("process and transport inventories disagree: online transport has no process: " + name)
            elif name not in registered:
                capacity_errors.append("process and transport inventories disagree: unregistered emulator process: " + name)
            elif name not in visible:
                booting.add(name)
        capacity_trusted = not capacity_errors
        result = {}
        device_errors = {}
        for d in devices:
            spec = d["spec"]
            try:
                if d["kind"] == "physical":
                    aliases = spec.get("serials", [])
                    candidates = [transports[s] for s in aliases if s in transports]
                    online = [e for e in candidates if e["online"]]
                    entry = dict(online[0]) if online else {"online": False}
                    if online:
                        hardware = self.adb_target(entry["serial"], "shell", "getprop", "ro.serialno").strip()
                        model = self.adb_target(entry["serial"], "shell", "getprop", "ro.product.model").strip()
                        if hardware != spec["hardware_serial"] or model != spec["model"]:
                            raise ObservationError("physical identity mismatch")
                        entry["identity"] = hardware
                else:
                    # Resolve the launch descriptor to storage on every observation.
                    # Launch and directory basenames need not match; the path and
                    # directory inode + config hash must still match registration.
                    self.validate_registration("emulator", spec)
                    if d.get("launch_token"):
                        entry = launch_observations.get(d["id"], {"trusted": False, "launch_state": "unknown"})
                        if not entry.get("trusted"):
                            raise ObservationError(entry.get("reason", "startup process identity unknown"))
                        entry = dict(entry)
                        entry["identity"] = spec["avd_identity"]
                        result[d["id"]] = entry
                        continue
                    hits = [e for e in emulators if e["avd"] == spec["avd_name"]]
                    if hits:
                        matching_processes = [p for p in processes if p["avd"] == spec["avd_name"]]
                        # Name is insufficient: verify actual process SDK executable and
                        # inherited AVD root. Unsupported ps formats fail closed.
                        if len(matching_processes) != 1 or not process_root_matches(matching_processes[0], spec):
                            raise ObservationError("running AVD root cannot be proven")
                    if len(hits) > 1:
                        raise ObservationError("duplicate writable AVD instances")
                    entry = dict(hits[0]) if hits else {"online": False}
                    if not hits and spec["avd_name"] in booting:
                        # qemu is alive but adb has no online transport: this
                        # one device is booting or wedged. The marker is scoped
                        # to its own observation; the pool keeps flowing.
                        entry["booting"] = True
                    entry["identity"] = spec["avd_identity"]
            except (ObservationError, OSError, ValueError) as exc:
                # Storage/identity faults attributable to one registration
                # isolate that device; they never mask global capacity.
                device_errors[d["id"]] = str(exc) or type(exc).__name__
                result[d["id"]] = {"trusted": False, "reason": device_errors[d["id"]]}
            else:
                result[d["id"]] = entry
        # Name alone cannot disambiguate same-name AVDs across SDK roots; this
        # registration conflict cannot be attributed, so capacity stays unknown.
        names = [d["spec"]["avd_name"] for d in devices if d["kind"] == "emulator"]
        if len(names) != len(set(names)):
            capacity_trusted = False
            capacity_errors.append("ambiguous AVD name across roots")
            for d in devices:
                if d["kind"] == "emulator" and names.count(d["spec"]["avd_name"]) > 1:
                    device_errors.setdefault(d["id"], "ambiguous AVD name across roots")
                    result[d["id"]] = {"trusted": False, "reason": "ambiguous AVD name across roots"}
        return {"complete": capacity_trusted and not device_errors,
                "capacity_trusted": capacity_trusted, "capacity_errors": capacity_errors,
                "devices": result, "device_errors": device_errors,
                "instances": [{"key": e["serial"], **e} for e in emulators]}

    def validate_registration(self, kind, spec):
        if kind != "emulator":
            return
        recorded_identity = spec.get("avd_identity")
        if not isinstance(recorded_identity, str) or not recorded_identity:
            raise ObservationError("AVD storage identity missing or malformed")
        is_v2 = recorded_identity.startswith("v2:")
        try:
            registered_path = Path(spec["avd_path"])
            path = registered_path.resolve(strict=True)
            if is_v2 and (not registered_path.is_absolute() or str(registered_path) != str(path)):
                raise ObservationError("v2 AVD registration path must be canonical and absolute")
            descriptor = path.parent / (spec["avd_name"] + ".ini")
            values = [line.split("=", 1)[1].strip()
                      for line in descriptor.read_text().splitlines()
                      if line.split("=", 1)[0].strip() == "path" and "=" in line]
            if len(values) != 1 or not Path(values[0]).is_absolute() or Path(values[0]).resolve(strict=True) != path:
                raise ObservationError("AVD launch descriptor does not point to registered storage")
        except ObservationError:
            raise
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            raise ObservationError("AVD launch descriptor or storage path missing or unreadable") from exc
        if is_v2:
            if not _valid_v2_identity(recorded_identity) or sys.platform != "darwin":
                raise ObservationError("AVD v2 storage identity cannot be verified")
            current_identity = avd_identity(path)
        else:
            current_identity = _legacy_avd_identity(path)
        if current_identity != recorded_identity:
            raise ObservationError("AVD storage identity changed")

    def start(self, device):
        spec = device["spec"]
        try:
            self.validate_registration("emulator", spec)
        except (ObservationError, OSError, ValueError) as exc:
            raise StartOutcomeError(str(exc), executed=False, completed=True) from exc
        command = ["/usr/bin/env", "ANDROID_AVD_HOME="+str(Path(spec["avd_path"]).resolve().parent),
                   "ANDROID_HOME="+str(Path(spec["sdk_root"]).resolve()),
                   "ANDROID_SDK_ROOT="+str(Path(spec["sdk_root"]).resolve())]
        if device.get("launch_token"):
            command.append("DEVICE_LIBRARY_LAUNCH_ID="+str(device["launch_token"]))
        command.extend([self.android, "emulator", "start", spec["avd_name"]])
        try:
            # Android CLI waits for readiness. Keep the long timeout and avoid
            # capturing emulator output through a pipe, which can block qemu.
            if self.runner == self._run:
                self._run(command, timeout=self.START_TIMEOUT_SECONDS, capture_output=False)
            else:
                self.runner(command)
        except (ObservationError, OSError, ValueError) as exc:
            if isinstance(exc, CommandNotStarted):
                raise StartOutcomeError(str(exc), executed=False, completed=True) from exc
            raise StartOutcomeError(str(exc), executed=True,
                                    completed=isinstance(exc, CommandFailure)) from exc
        return {"launch_completed": True}

    def launch_quiescent(self, device, launch_token, timeout=None):
        """Prove the completed launch left no descendant carrying its token."""
        if not launch_token:
            return False
        command = ["ps", "eww", "-U", str(os.getuid()), "-o", "pid=,command="]
        output = self._command(command, timeout=timeout or 90)
        marker = re.compile(r"(?:^|\s)DEVICE_LIBRARY_LAUNCH_ID=" + re.escape(str(launch_token)) + r"(?:\s|$)")
        for line in output.splitlines():
            if not line.strip():
                continue
            fields = line.strip().split(maxsplit=1)
            if len(fields) != 2 or not fields[0].isdigit():
                raise ObservationError("host process inventory malformed during launch proof")
            if marker.search(fields[1]):
                return False
        return True

    def stop(self, device, observation):
        self.runner([self.android, "emulator", "stop", observation["serial"]])

    def healthy(self, device, observation):
        return self.ready(device, observation)

    def ready(self, device, observation, timeout=None):
        if not observation.get("online"):
            return False
        serial = observation["serial"]
        deadline = time.monotonic() + timeout if timeout is not None else None
        remaining = max(0.01, deadline-time.monotonic()) if deadline is not None else 90
        booted = self.adb_target(serial, "shell", "getprop", "sys.boot_completed",
                                 timeout=remaining).strip()
        if booted != "1":
            return False
        remaining = max(0.01, deadline-time.monotonic()) if deadline is not None else 90
        self.adb_target(serial, "shell", "dumpsys", "window", "windows", timeout=remaining)
        return True

    def layout(self, serial):
        # First-use instrumentation installation logs share stdout with JSON.
        # Use the CLI's machine-output file, never trim/guess JSON in log text.
        # Preparation needs a current tree, not an idle UI: a running stopwatch
        # makes CLI 1.0.16261425 exit 0 without a file unless --no-idle is set.
        with tempfile.TemporaryDirectory(prefix="device-library-layout-") as directory:
            for attempt in range(3):
                # Boot completion can precede the first obtainable layout. Reobserve
                # only a missing output, with a fresh path so a stale file cannot pass.
                path = Path(directory) / f"layout-{attempt}.json"
                self.runner([self.android, "layout", "--device", serial, "--full", "--no-idle",
                             "--output", str(path)])
                try:
                    raw = path.read_text(encoding="utf-8")
                except FileNotFoundError as exc:
                    if attempt == 2:
                        raise ObservationError("layout output file missing or unreadable") from exc
                    time.sleep(1)
                    continue
                except (OSError, UnicodeError) as exc:
                    raise ObservationError("layout output file missing or unreadable") from exc
                try:
                    return layout_nodes(raw)
                except (ValueError, RecursionError) as exc:
                    raise ObservationError("layout output file contains invalid JSON") from exc

    def prepare(self, device, observation):
        actions = []
        if not observation.get("online"):
            return {"healthy": False, "recoveries": []}
        if device["kind"] == "physical" and device["spec"].get("model") == "Pixel 7" and device["spec"].get("lock_policy") == "no-credential-wake":
            if self._credential_reported(observation["serial"]):
                raise CredentialPolicyConflict(CredentialPolicyConflict.message)
            actions.append({"kind": "wake", **self.recover(device, observation, "wake")})
        if device["kind"] == "emulator":
            nodes = self.layout(observation["serial"])
            if any(n.get("resourceId") == "android:id/aerr_close" for n in nodes):
                actions.append({"kind": "close-system-anr", **self.recover(device, observation, "close-system-anr")})
        return {"healthy": self.healthy(device, observation), "recoveries": actions}

    def _credential_reported(self, serial):
        """Positive lockscreen-credential evidence only.

        A no-credential-wake registration cannot be woken past a PIN, pattern or
        password, so a reported credential fails preparation before any wake
        retry. Unreadable or unrecognized lock-settings output reports nothing;
        recover() then checks for explicit secure-keyguard evidence before wake.
        """
        try:
            dump = self.adb_target(serial, "shell", "dumpsys", "lock_settings", timeout=2)
        except ObservationError:
            return False
        types = re.findall(r"\bCredentialType:\s*(\w+)", dump)
        if types:
            return any(t != "NONE" for t in types)
        qualities = re.findall(r"\bQuality:\s*(\d+)", dump)
        if qualities:
            return any(int(q) != 0 for q in qualities)
        return False

    @staticmethod
    def _policy_unlocked(policy):
        # Explicit unlocked evidence; unknown OS formats remain unknown.
        fields = re.findall(r"\b(isStatusBarKeyguard|mShowingLockscreen|mKeyguardShowing|isKeyguardShowing)\s*[=:]\s*(true|false)\b", policy)
        credential = re.search(r"\b(?:mInputRestricted|isKeyguardSecure|mKeyguardSecure)\s*[=:]\s*true\b", policy)
        if fields:
            unlocked = all(v == "false" for _, v in fields)
        else:
            # Android 15 KeyguardServiceDelegate omits the legacy fields.
            # Both explicit signals are required; absent or conflicting
            # values never count as unlocked.
            modern = re.findall(r"\b(inputRestricted|dreaming)\s*[=:]\s*(true|false)\b", policy)
            unlocked = ({name for name, _ in modern} == {"inputRestricted", "dreaming"}
                        and all(v == "false" for _, v in modern))
        return unlocked and not credential

    @staticmethod
    def _policy_has_credential(policy):
        fields = re.findall(
            r"\b(isKeyguardSecure|mKeyguardSecure|keyguardSecure)\s*[=:]\s*(true|false)\b",
            policy)
        return any(value == "true" for _, value in fields)

    def _verify_no_credential(self, serial):
        # Read an explicit secure-keyguard signal before sending any wake or
        # dismiss action. A locksettings get-disabled=false result is ambiguous:
        # AOSP also reports false for the no-credential Swipe lock screen.
        policy = self.adb_target(serial, "shell", "dumpsys", "window", "policy", timeout=2)
        if self._policy_has_credential(policy):
            raise CredentialPolicyConflict(CredentialPolicyConflict.message)

    def _verify_unlocked(self, serial):
        # Wake/dismiss can finish while keyguard is still leaving doze. Bound
        # both observations and elapsed time; each real adb read shares the budget.
        deadline = time.monotonic() + 2
        for attempt in range(21):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            policy = self.adb_target(serial, "shell", "dumpsys", "window", "policy", timeout=remaining)
            if self._policy_unlocked(policy):
                return
            if attempt < 20:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(.1, remaining))
        raise VerificationError("unlock not verified")

    def recover(self, device, observation, kind):
        serial = observation["serial"]
        if kind == "wake":
            if device["kind"] != "physical" or device["spec"].get("model") != "Pixel 7" or device["spec"].get("lock_policy") != "no-credential-wake":
                raise ObservationError("wake policy not registered")
            self._verify_no_credential(serial)
            self.adb_target(serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
            self.adb_target(serial, "shell", "wm", "dismiss-keyguard")
            self._verify_unlocked(serial)
        elif kind == "close-system-anr":
            if device["kind"] != "emulator":
                raise ObservationError("system ANR recovery limited to emulators")
            nodes = self.layout(serial)
            window = self.adb_target(serial, "shell", "dumpsys", "window", "windows")
            if not re.search(r"(?:Application Not Responding|ANR):?\s+(?:com\.android\.systemui|system_server|system|android)(?=[\s}]|$)", window, re.I):
                raise ObservationError("system ANR window not verified")
            system_text = any(n.get("package") == "android" and
                              re.search(r"(?:System UI|system process).*?(?:isn't responding|not responding)", n.get("text", ""), re.I)
                              for n in nodes)
            buttons = [n for n in nodes if n.get("package") == "android" and
                       n.get("resourceId") == "android:id/aerr_close" and n.get("enabled") is True]
            if not system_text or len(buttons) != 1:
                raise ObservationError("system ANR Close identity not verified")
            b = buttons[0].get("bounds")
            if isinstance(b, dict):
                coords = [b.get(k) for k in ("left", "top", "right", "bottom")]
            elif isinstance(b, list) and len(b) == 4:
                coords = b
            else:
                raise ObservationError("Close bounds unknown")
            if not all(isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in coords):
                raise ObservationError("invalid Close bounds")
            x1, y1, x2, y2 = coords
            if x2 <= x1 or y2 <= y1:
                raise ObservationError("invalid Close bounds")
            self.adb_target(serial, "shell", "input", "tap", str((x1+x2)//2), str((y1+y2)//2))
            after = self.layout(serial)
            if any(n.get("resourceId") == "android:id/aerr_close" for n in after):
                raise ObservationError("ANR Close did not clear dialog")
        else:
            raise ObservationError("unsupported recovery")
        if not self.healthy(device, observation):
            raise ObservationError("recovery health not verified")
        return {"interrupted": kind == "close-system-anr", "baseline": "retained; borrower actions unobserved",
                "verified": "Android system ANR resource/window/package; Close cleared; health checked" if kind == "close-system-anr" else "explicit unlocked keyguard fields; health checked"}


_ATTR_VOL_UUID = 0x00040000
_V2_IDENTITY = re.compile(
    r"v2:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):"
    r"([1-9][0-9]{0,19}):([0-9a-f]{64})\Z")


class _AttrList(ctypes.Structure):
    _fields_ = [("bitmapcount", ctypes.c_uint16), ("reserved", ctypes.c_uint16),
                ("commonattr", ctypes.c_uint32), ("volattr", ctypes.c_uint32),
                ("dirattr", ctypes.c_uint32), ("fileattr", ctypes.c_uint32),
                ("forkattr", ctypes.c_uint32)]


def _directory_stat(path):
    return Path(path).stat()


def _volume_uuid(path):
    if sys.platform != "darwin":
        raise ObservationError("AVD volume UUID is only available on macOS")
    try:
        getattrlist = ctypes.CDLL(None, use_errno=True).getattrlist
        getattrlist.argtypes = [ctypes.c_char_p, ctypes.POINTER(_AttrList),
                                ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong]
        getattrlist.restype = ctypes.c_int
        attributes = _AttrList(5, 0, 0, _ATTR_VOL_UUID, 0, 0, 0)
        buffer = ctypes.create_string_buffer(20)
        result = getattrlist(os.fsencode(path), ctypes.byref(attributes), buffer,
                             ctypes.sizeof(buffer), 0)
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        raise ObservationError("AVD volume UUID unavailable") from exc
    if result != 0 or struct.unpack_from("=I", buffer.raw)[0] != ctypes.sizeof(buffer):
        raise ObservationError("AVD volume UUID unavailable")
    value = str(uuid.UUID(bytes=buffer.raw[4:20]))
    if value == str(uuid.UUID(int=0)):
        raise ObservationError("AVD volume UUID unavailable")
    return value


def _storage_identity_parts(path):
    resolved = Path(path).resolve(strict=True)
    before = _directory_stat(resolved)
    if not stat.S_ISDIR(before.st_mode):
        raise ObservationError("AVD storage path is not a directory")
    config_digest = hashlib.sha256((resolved / "config.ini").read_bytes()).hexdigest()
    after = _directory_stat(resolved)
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        raise ObservationError("AVD storage changed during identity check")
    return resolved, before, config_digest


def _legacy_avd_identity(path):
    _, st, config_digest = _storage_identity_parts(path)
    return f"{st.st_dev}:{st.st_ino}:{config_digest}"


def _valid_v2_identity(value):
    if not isinstance(value, str):
        return False
    match = _V2_IDENTITY.fullmatch(value)
    if not match or int(match.group(2)) > 2**64 - 1:
        return False
    return uuid.UUID(match.group(1)).int != 0


def avd_identity(path):
    resolved, st, config_digest = _storage_identity_parts(path)
    if sys.platform != "darwin":
        return f"{st.st_dev}:{st.st_ino}:{config_digest}"
    volume_uuid = _volume_uuid(resolved)
    # st_dev and inode must still identify the directory read before the UUID lookup.
    after = _directory_stat(resolved)
    if (st.st_dev, st.st_ino) != (after.st_dev, after.st_ino):
        raise ObservationError("AVD storage changed during identity check")
    return f"v2:{volume_uuid}:{st.st_ino}:{config_digest}"


class FakeAdapter:
    """Explicit sandbox fixture; cannot invoke a real device tool."""
    supports_readiness_timeout = True
    supports_launch_quiescence_timeout = True

    def __init__(self, fixture):
        self.path = Path(fixture)
        self.calls = []
        self.launches = {}

    def read(self):
        return json.loads(self.path.read_text())

    def observe(self, devices):
        f = self.read()
        if not f.get("complete", True):
            raise ObservationError("fixture incomplete")
        errors = dict(f.get("device_errors", {}))
        capacity = f.get("capacity_trusted", True)
        result = {}
        for d in devices:
            if d["id"] in errors:
                result[d["id"]] = {"trusted": False, "reason": errors[d["id"]]}
            else:
                entry = dict(f.get("devices", {}).get(d["id"], {"online": False}))
                if d.get("launch_token"):
                    if self.launches.get(d["id"]) == d["launch_token"] and entry.get("online"):
                        entry["trusted"] = True
                        entry["launch_state"] = "associated"
                    elif not entry.get("online"):
                        entry.update(trusted=True, booting=False, launch_state="absent")
                    else:
                        entry.update(trusted=False, launch_state="unknown",
                                     reason="fixture process is not tied to this launch")
                result[d["id"]] = entry
        return {"complete": capacity and not errors, "capacity_trusted": capacity,
                "capacity_errors": [] if capacity else ["fixture capacity untrusted"],
                "devices": result, "device_errors": errors,
                "instances": f.get("instances", [])}

    def change(self, device, running):
        f = self.read()
        self.calls.append(("start" if running else "stop", device["id"]))
        if f.get("fail_" + ("start" if running else "stop")):
            raise ObservationError("fixture injected lifecycle failure")
        if running and device.get("launch_token"):
            self.launches[device["id"]] = device["launch_token"]
        serial = "emulator-" + device["id"][:6]
        f.setdefault("devices", {})[device["id"]] = {"online": running, "serial": serial, "transport": "1", "identity": device["spec"].get("avd_identity", device["id"])}
        f["instances"] = [e for e in f.get("instances", []) if e.get("device_id") != device["id"]]
        if running:
            f["instances"].append({"key": serial, "serial": serial, "device_id": device["id"]})
        else:
            self.launches.pop(device["id"], None)
        self.path.write_text(json.dumps(f))

    def validate_registration(self, kind, spec):
        pass

    def start(self, device):
        self.change(device, True)

    def stop(self, device, observation):
        self.change(device, False)

    def healthy(self, device, observation):
        return observation.get("online", False) and not self.read().get("unhealthy", False)

    def ready(self, device, observation, timeout=None):
        return self.healthy(device, observation)

    def launch_quiescent(self, device, launch_token, timeout=None):
        return self.launches.get(device["id"]) != launch_token

    def prepare(self, device, observation):
        return {"healthy": self.healthy(device, observation), "recoveries": []}

    def recover(self, device, observation, kind):
        self.calls.append((kind, device["id"]))
        if self.read().get("fail_recover"):
            raise ObservationError("fixture recovery failed")
        return {"interrupted": kind == "close-system-anr", "baseline": "retained"}


def layout_nodes(raw):
    """Flatten Android CLI JSON, retaining only actual element dictionaries.

    JSON schema differences that omit package/resource identity are unsupported
    and will be rejected by recovery rather than clicking a guessed Close.
    """
    value = json.loads(raw)
    if not isinstance(value, (dict, list)):
        raise ObservationError("layout must be JSON object or array")
    result = []
    def visit(node):
        if isinstance(node, dict):
            if "resourceId" in node or "text" in node:
                item = dict(node)
                # CLI versions may call the Android package field packageName.
                if "package" not in item and "packageName" in item:
                    item["package"] = item["packageName"]
                result.append(item)
            for child in node.values():
                if isinstance(child, (dict, list)):
                    visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)
    visit(value)
    return result
