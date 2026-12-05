"""Durable arbitration. All external actions happen between committed phases."""
import collections
import contextlib
import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import time
import uuid
import threading
import functools
from datetime import datetime, timezone
from pathlib import Path

from .adapter import CredentialPolicyConflict, ObservationError, VerificationError
from . import process

SCHEMA = 1
POLICY = "cooperative-v1"
TTL = 1800
# Give abandoned unknown operations a full day to resolve before considering
# the narrowly verified offline-emulator exception during operator reconcile.
STALE_UNKNOWN_OPERATION_SECONDS = 24 * 60 * 60
MAX_LEASE = 7200
EMULATOR_RETENTION_SECONDS = 30 * 60
DEFAULT_EMULATOR_CAPACITY = 3
MAX_EMULATOR_CAPACITY = 64
BOOT_OBSERVATION_SECONDS = 900
BOOT_OBSERVATION_INTERVAL = 0.25
BOOT_ABSENCE_GRACE_SECONDS = 15


def _validated_capacity(value):
    """Host-configured emulator capacity: one small integer, never a guess."""
    if type(value) is not int or not 1 <= value <= MAX_EMULATOR_CAPACITY:
        raise Fault("invalid_emulator_capacity", 2, details={
            "message": f"emulator capacity must be an integer in 1..{MAX_EMULATOR_CAPACITY}"})
    return value


class Fault(Exception):
    def __init__(self, reason, code=2, *, details=None):
        self.reason, self.code = reason, code
        self.details = details
        super().__init__(reason)


def ident():
    return uuid.uuid4().hex


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def secure_write(path, value):
    path = Path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(value)
        out.flush()
        os.fsync(out.fileno())


class Library:
    def __init__(self, directory, adapter, *, initialize=False, clock=time.monotonic, wall=time.time, capacity=None):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        if capacity is not None:
            _validated_capacity(capacity)  # Fail before touching the ledger.
        self.adapter, self.clock, self.wall = adapter, clock, wall
        self.boot_observation_seconds = BOOT_OBSERVATION_SECONDS
        self.boot_observation_interval = BOOT_OBSERVATION_INTERVAL
        self.boot_absence_grace_seconds = BOOT_ABSENCE_GRACE_SECONDS
        self._lock = threading.RLock()
        self._local = threading.local()
        self._revision = 0
        self._inventory_signature = None
        self._last_instances = []
        self._observation_unknown = False
        path = self.root / "ledger.sqlite3"
        if not path.exists() and not initialize:
            raise Fault("ledger_missing: explicit init or offline restore required", 6)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=5000")
        os.chmod(path, 0o600)
        existing_schema = self.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        if existing_schema:
            version = self.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if not version or version[0] != str(SCHEMA):
                self.db.close()
                raise Fault("unsupported_schema", 6)
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY,kind TEXT NOT NULL,alias TEXT NOT NULL,
          spec TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'offline',fence INTEGER NOT NULL DEFAULT 0,
          observation TEXT NOT NULL DEFAULT '{}',observed REAL,version INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS emulator_retention(device TEXT PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
          expires_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS bindings(id INTEGER PRIMARY KEY,device TEXT,observation TEXT,epoch TEXT,at REAL);
        CREATE TABLE IF NOT EXISTS requests(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE,
          borrower TEXT,session TEXT,request_key TEXT,body TEXT,state TEXT,deadline REAL,created REAL,
          UNIQUE(borrower,session,request_key));
        CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY,request TEXT UNIQUE REFERENCES requests(id),
          device TEXT REFERENCES devices(id),borrower TEXT,session TEXT,token_hash TEXT,fence INTEGER,
          epoch TEXT,state TEXT,start REAL,heartbeat REAL,deadline REAL,maximum REAL,reason TEXT,closed_at REAL);
        CREATE UNIQUE INDEX IF NOT EXISTS occupied_device ON leases(device) WHERE state != 'closed';
        CREATE TABLE IF NOT EXISTS claims(key TEXT PRIMARY KEY,device TEXT,state TEXT,operation TEXT);
        CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY,device TEXT,lease TEXT,kind TEXT,
          state TEXT,epoch TEXT,fence INTEGER,observation TEXT,result TEXT,created REAL);
        CREATE TABLE IF NOT EXISTS handoffs(id TEXT PRIMARY KEY,lease TEXT,operation TEXT,fence INTEGER,
          epoch TEXT,state TEXT,ack TEXT,source TEXT,created REAL);
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,at REAL,epoch TEXT,
          type TEXT,device TEXT,lease TEXT,request TEXT,operation TEXT,payload TEXT);
        ''')
        meta = dict(self.db.execute("SELECT key,value FROM meta"))
        if meta and int(meta.get("schema", "0")) != SCHEMA:
            raise Fault("unsupported_schema", 6)
        if not meta:
            if not initialize:
                raise Fault("ledger_uninitialized", 6)
            with self.tx():
                for k, v in {"schema": str(SCHEMA), "library_id": ident(), "policy": POLICY}.items():
                    self.db.execute("INSERT INTO meta VALUES(?,?)", (k, v))
        self.epoch = ident()
        self.library_id = self.db.execute("SELECT value FROM meta WHERE key='library_id'").fetchone()[0]
        stored_capacity = self.db.execute("SELECT value FROM meta WHERE key='emulator_capacity'").fetchone()
        if capacity is None:
            if stored_capacity is None:
                self.capacity = DEFAULT_EMULATOR_CAPACITY
            else:
                try:
                    self.capacity = _validated_capacity(int(stored_capacity[0]))
                except (ValueError, Fault):
                    self.db.close()
                    raise Fault("invalid_emulator_capacity", 6)
        else:
            self.capacity = _validated_capacity(capacity)
            if stored_capacity is None or stored_capacity[0] != str(capacity):
                with self.tx():
                    self.db.execute("INSERT OR REPLACE INTO meta VALUES('emulator_capacity',?)", (str(capacity),))
                    self.event("emulator_capacity_configured", payload={
                        "capacity": capacity,
                        "previous": int(stored_capacity[0]) if stored_capacity and stored_capacity[0].isdigit() else None})
        self.complete = False
        self.capacity_trusted = False
        self._isolated_devices = {}
        # In-memory consecutive-pass counter for automatic unquarantine;
        # a coordinator restart simply restarts the two-tick evidence count.
        self._unquarantine_passes = {}
        self._tick_running = False
        self._tick_active = False
        self.last_observation = None
        self.last_observation_error = None
        # Bounded device I/O runs on executor workers, never in the control
        # loop. The queue is in-memory only: durable intents (expired leases,
        # waiting operations, queued requests) are re-derived every control
        # tick, and in-flight work is claimed by conditional state transitions.
        self._job_condition = threading.Condition()
        self._pending_jobs = collections.deque()
        self._pending_keys = set()
        self._inflight_jobs = {}
        self._busy_devices = set()
        # Leaf gates, acquired only inside external() with the state lock
        # released: starts are serialized globally, observations one at a time.
        self._start_gate = threading.Lock()
        self._observe_gate = threading.Lock()
        self._control_health = {"state": "not_started", "last_success": None, "last_duration": None, "last_error": None}
        self._executor_health = {"state": "not_started", "last_success": None, "last_duration": None, "last_error": None}
        self.previous_clock, self.previous_wall = self.clock(), self.wall()
        # Every restart fences all outstanding occupancy. No old external action is replayed.
        with self.tx():
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('epoch',?)", (self.epoch,))
            self.db.execute("UPDATE devices SET fence=fence+1,state='quarantined' WHERE id IN (SELECT device FROM leases WHERE state != 'closed')")
            self.db.execute("UPDATE leases SET state='revoked',reason='coordinator_restart' WHERE state != 'closed'")
            self.db.execute("UPDATE operations SET state='unknown' WHERE state IN ('prepared','running','waiting')")
            self.db.execute("UPDATE requests SET state='cancelled' WHERE state='queued'")
            self.event("coordinator_started", payload={"policy": POLICY, "old_operations_require_attestation": True})
        self.reconcile()

    @contextlib.contextmanager
    def locked(self):
        self._lock.acquire()
        self._local.depth = getattr(self._local, "depth", 0) + 1
        try:
            yield
        finally:
            self._local.depth -= 1
            self._lock.release()

    def external(self, function, *args):
        # Release the state mutex as well as the DB transaction before slow work.
        # The reservation/fence must be revalidated by the caller on return.
        depth = getattr(self._local, "depth", 0)
        for _ in range(depth):
            self._lock.release()
        self._local.depth = 0
        try:
            return function(*args)
        finally:
            for _ in range(depth):
                self._lock.acquire()
            self._local.depth = depth

    @contextlib.contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
            self._revision += 1
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def event(self, kind, *, device=None, lease=None, request=None, operation=None, payload=None):
        self.db.execute("INSERT INTO events(at,epoch,type,device,lease,request,operation,payload) VALUES(?,?,?,?,?,?,?,?)",
                        (self.wall(), self.epoch, kind, device, lease, request, operation, json.dumps(payload or {})))

    @staticmethod
    def unpack(row):
        if row is None:
            return None
        d = dict(row)
        for key in ("spec", "observation", "body", "result", "payload"):
            if key in d and d[key] is not None:
                d[key] = json.loads(d[key])
        d.pop("token_hash", None)
        return d

    def devices(self):
        devices = []
        for row in self.db.execute("SELECT * FROM devices ORDER BY alias,id"):
            device = self.unpack(row)
            task = self._device_task(device["id"])
            if task:
                device["task"] = task
            device["attention"] = self._attention(device["id"])
            devices.append(device)
        return devices

    def claims(self):
        # Every claim carries the borrower task label of the active lease on
        # the claimed device (from requests.body.task); "" when unlabeled,
        # unclaimed by a device, or only reserved/reclaim claims exist.
        return [{**dict(c), "task": self._device_task(c["device"])}
                for c in self.db.execute("SELECT * FROM claims ORDER BY key")]

    def _device_task(self, device):
        if not device:
            return ""
        # occupied_device guarantees at most one non-closed lease per device.
        r = self.db.execute("SELECT r.body FROM leases l JOIN requests r ON l.request=r.id "
                            "WHERE l.device=? AND l.state!='closed'", (device,)).fetchone()
        task = json.loads(r[0]).get("task") if r else None
        return task if isinstance(task, str) else ""

    def _attention(self, device):
        l = self.db.execute("SELECT * FROM leases WHERE device=? AND state!='closed'", (device,)).fetchone()
        if not l:
            return None
        state, reason = self._lease_validity(l)
        if state not in ("expired", "fenced", "revoked"):
            return None
        op = self.db.execute("SELECT * FROM operations WHERE lease=? AND kind='auto-reclaim' ORDER BY created DESC LIMIT 1", (l["id"],)).fetchone()
        r = self.db.execute("SELECT body FROM requests WHERE id=?", (l["request"],)).fetchone()
        return {"state": "reclaim_pending" if op and op["state"] in ("running", "waiting") else "manual_intervention_required",
                "lease": l["id"], "request": l["request"], "borrower": l["borrower"],
                "session": l["session"], "task": json.loads(r[0]).get("task"),
                "reason": reason, "occupancy_retained": True,
                "message": "Lease unusable; stop all direct actions and streams. Occupancy remains reserved until verified safe.",
                "remedy": "Stop all direct actions/streams, return the lease with --stopped; ask the operator to verify unknown coordinator operations before reconciliation.",
                "reclaim": self.unpack(op) if op else None}

    def register(self, kind, alias, spec):
        if not isinstance(spec, dict):
            raise Fault("spec_must_be_object")
        if kind not in ("physical", "emulator") or not isinstance(alias, str) or not alias.strip():
            raise Fault("invalid_registration")
        required = ("hardware_serial", "model", "serials") if kind == "physical" else ("avd_name", "avd_path", "avd_identity", "sdk_root")
        if any(not spec.get(k) for k in required):
            raise Fault("incomplete_identity")
        string_fields = ("hardware_serial", "model") if kind == "physical" else required
        if any(not isinstance(spec[k], str) or not spec[k].strip() for k in string_fields):
            raise Fault("identity_fields_must_be_nonempty_strings")
        if kind == "emulator" and spec["avd_identity"].startswith("v2:"):
            registered_path = Path(spec["avd_path"])
            if not registered_path.is_absolute():
                raise Fault("v2 AVD registration path must be absolute", 5)
            try:
                spec = dict(spec)
                spec["avd_path"] = str(registered_path.resolve(strict=True))
            except (OSError, RuntimeError, ValueError) as exc:
                raise Fault("invalid_registration: AVD storage path missing or unreadable", 5) from exc
        if kind == "physical" and (not isinstance(spec["serials"], list) or not spec["serials"] or any(not isinstance(serial, str) or not serial.strip() or serial.startswith("-") for serial in spec["serials"])):
            raise Fault("serials_must_be_nonempty_string_array")
        capabilities = spec.get("capabilities", {})
        if not self._tags_valid(capabilities):
            raise Fault("capabilities_must_be_scalar_object")
        if "lock_policy" in spec and spec["lock_policy"] != "no-credential-wake":
            raise Fault("unsupported_lock_policy")
        if kind == "emulator" and str(spec["avd_name"]).startswith("-"):
            raise Fault("invalid_avd_name")
        if kind == "emulator" and "gpu" in spec and (not isinstance(spec["gpu"], str) or not spec["gpu"].strip() or spec["gpu"].startswith("-")):
            raise Fault("invalid_gpu_mode")
        try:
            self.external(self.adapter.validate_registration, kind, spec)
        except (ObservationError, OSError, ValueError) as exc:
            raise Fault("invalid_registration: " + str(exc), 5) from exc
        for d in self.devices():
            if d["state"] == "retired":
                continue
            s = d["spec"]
            if kind == d["kind"] and (s.get("hardware_serial") == spec.get("hardware_serial") if kind == "physical" else s.get("avd_path") == spec.get("avd_path")):
                raise Fault("identity_already_registered")
            if kind == d["kind"] == "physical" and set(s["serials"]) & set(spec["serials"]):
                raise Fault("transport_alias_already_registered")
        device = ident()
        with self.tx():
            self.db.execute("INSERT INTO devices(id,kind,alias,spec) VALUES(?,?,?,?)", (device, kind, alias, json.dumps(spec)))
            self.event("device_registered", device=device, payload={"kind": kind, "alias": alias, "baseline": "retained; not certified clean"})
        self.reconcile()
        d = self.device(device)
        if d["kind"] == "emulator" and d["observation"].get("online"):
            with self.tx():
                self.db.execute("UPDATE devices SET state='quarantined' WHERE id=?", (device,))
                self.event("foreign_handoff_required", device=device)
        return self.device(device)

    def retire(self, device, reason, stopped=False):
        """Retire registration metadata only; never stop/delete the actual device."""
        d = self.device(device)
        if not isinstance(reason, str) or not reason.strip():
            raise Fault("retirement_reason_required")
        if stopped is not True:
            raise Fault("retirement_requires_old_client_stopped", 5)
        if self.db.execute("SELECT 1 FROM leases WHERE device=? AND state!='closed'", (device,)).fetchone():
            raise Fault("retirement_refused_occupied", 5)
        if self.db.execute("SELECT 1 FROM operations WHERE device=? AND state IN ('prepared','running','unknown','waiting')", (device,)).fetchone():
            raise Fault("retirement_refused_unresolved_operation", 5)
        if d["state"] == "retired":
            return d
        with self.tx():
            self.db.execute("UPDATE devices SET state='retired',fence=fence+1,version=version+1 WHERE id=?", (device,))
            self.db.execute("DELETE FROM emulator_retention WHERE device=?", (device,))
            # Runtime instances remain globally accounted; retirement does not
            # imply that an emulator process ended or transfer ownership.
            self.db.execute("UPDATE claims SET device=NULL,state=CASE WHEN state='live' THEN 'foreign' ELSE state END WHERE device=?", (device,))
            self.event("device_retired", device=device, payload={"reason": reason, "old_client_stopped": True, "device_action": "none; metadata only"})
        self.complete = False
        self.capacity_trusted = False
        self.last_observation_error = "registration_retired_reconciliation_required"
        return self.device(device)

    def device(self, device):
        row = self.db.execute("SELECT * FROM devices WHERE id=?", (device,)).fetchone()
        if not row:
            raise Fault("device_not_found")
        return self.unpack(row)

    def delete(self, device):
        """Delete retired metadata using existing observations only; no adapter calls."""
        with self.tx():
            d = self.device(device)
            if d["state"] != "retired":
                raise Fault("deletion_requires_retired", 5)
            if self.db.execute("SELECT 1 FROM leases WHERE device=? AND state IS NOT 'closed'", (device,)).fetchone():
                raise Fault("deletion_refused_unclosed_lease", 5)
            if self.db.execute("SELECT 1 FROM claims WHERE device=?", (device,)).fetchone():
                raise Fault("deletion_refused_claim", 5)
            if self.db.execute("""SELECT 1 FROM requests r WHERE
                    (json_extract(r.body,'$.device')=? OR r.id IN (SELECT request FROM leases WHERE device=?))
                    AND COALESCE(r.state,'') NOT IN ('closed','cancelled','timed_out','expired')""", (device, device)).fetchone():
                raise Fault("deletion_refused_pending_request", 5)
            unresolved = self.db.execute("""SELECT id,state FROM operations WHERE
                    (device=? OR lease IN (SELECT id FROM leases WHERE device=?))
                    AND COALESCE(state,'') NOT IN ('completed','cancelled','operator_verified_ended')""", (device, device)).fetchone()
            if unresolved:
                raise Fault("deletion_refused_unresolved_operation", 5,
                            details={"operation_id": unresolved["id"], "state": unresolved["state"]})
            if self.db.execute("""SELECT 1 FROM handoffs WHERE state IS NOT 'completed' AND
                    (lease IN (SELECT id FROM leases WHERE device=?) OR
                     operation IN (SELECT id FROM operations WHERE device=?))""", (device, device)).fetchone():
                raise Fault("deletion_refused_pending_handoff", 5)

            # Retirement excludes a registration from discovery. Include positive
            # evidence from replacement registrations and foreign instances too.
            related = [d]
            for other in self.devices():
                if other["id"] == device or other["kind"] != d["kind"]:
                    continue
                a, b = d["spec"], other["spec"]
                if d["kind"] == "physical":
                    same = (a["hardware_serial"] == b["hardware_serial"] or
                            bool(set(a["serials"]) & set(b["serials"])))
                else:
                    same = any(a[k] == b[k] for k in ("avd_name", "avd_path", "avd_identity"))
                if same:
                    related.append(other)
            serials = {r["observation"].get("serial") for r in related} - {None}
            if d["kind"] == "physical":
                serials.update(d["spec"]["serials"])
            if (any(r["observation"].get("online") for r in related) or
                    any(i.get("device_id") == device or i.get("serial") in serials or
                        (d["kind"] == "emulator" and i.get("avd") == d["spec"]["avd_name"])
                        for i in self._last_instances) or
                    any(c["key"] in serials for c in self.db.execute("SELECT key FROM claims"))):
                raise Fault("deletion_refused_observed_online", 5)

            # Keep closed chains and their public device ID without retaining an
            # inventory row or breaking SQLite's live-device foreign key.
            for row in self.db.execute("SELECT id FROM leases WHERE device=?", (device,)).fetchall():
                self.db.execute("INSERT INTO meta VALUES(?,?)", ("lease_device:"+row["id"], device))
            self.db.execute("UPDATE leases SET device=NULL WHERE device=?", (device,))
            self.event("device_deleted", device=device, payload={
                "registration": d, "actor": {"uid": os.getuid(), "role": "operator"},
                "device_action": "none; metadata only"})
            self.db.execute("DELETE FROM devices WHERE id=?", (device,))
        return {"state": "deleted", "id": device}

    def _topology(self):
        return tuple(tuple(row) for row in self.db.execute("SELECT id,kind,spec,state,fence,observation FROM devices ORDER BY id")), tuple(tuple(row) for row in self.db.execute("SELECT * FROM claims ORDER BY key")), tuple(tuple(row) for row in self.db.execute("SELECT id,state FROM operations WHERE state IN ('prepared','running') ORDER BY id"))

    def reconcile(self, *, timeout=None, include_observation=False):
        """Observation is never assumed complete following a failed command.

        Trust is two-level: global emulator capacity (adb/process agreement)
        and per-device identity/health. A capacity failure blocks emulator
        starts and lifecycle verification; a per-device failure isolates only
        that device and leaves healthy unrelated devices schedulable. Identity
        conflicts that cannot be attributed stay conservative at capacity level.

        Trust flags describe the last applied observation, never an in-flight
        one: executor jobs observe concurrently, so observing must not dip
        trust for unrelated work. Failure outcomes below still clear it.
        """
        try:
            observation_deadline = time.monotonic() + timeout if timeout is not None else None
            # A state transaction committed during observation discards the
            # snapshot; reobserve so callers never act on a pre-change view.
            # Calls with an explicit deadline keep retrying superseded reads
            # until that budget is spent; unbounded callers retain the original
            # three-attempt cap.
            attempts = 0
            while True:
                if (attempts and observation_deadline is not None
                        and time.monotonic() >= observation_deadline):
                    return {"complete": False, "reason": "observation_superseded", "claims": self.count_claims()}
                if observation_deadline is None and attempts >= 3:
                    return {"complete": False, "reason": "observation_superseded", "claims": self.count_claims()}
                attempts += 1
                revision = self._topology()
                observe_devices = [d for d in self._observation_devices() if d["state"] != "retired"]
                remaining = (max(0.01, observation_deadline-time.monotonic())
                             if observation_deadline is not None else None)
                observation = self.external(self._observe_gated, observe_devices, remaining)
                if revision == self._topology():
                    break
                self.last_observation_error = "observation_superseded"
            capacity = observation.get("capacity_trusted", observation.get("complete") is True)
            device_errors = observation.get("device_errors", {})
            with self.tx():
                # Settle leases the reconciler itself revoked on observation
                # evidence (connection change, untrusted observation): with no
                # unresolved operation on the device, occupancy is closed
                # mechanically, exactly as an operator reconcile would close
                # it. Restart fencing and clock/operation-doubt revocations
                # carry no such per-tick evidence and stay manual.
                for l in self.db.execute("SELECT * FROM leases WHERE state='revoked' AND reason IN ('connection_changed','observation_untrusted')").fetchall():
                    if self.db.execute("""SELECT 1 FROM operations WHERE state IN ('prepared','running','unknown','waiting')
                            AND (device=? OR lease=?)""", (l["device"], l["id"])).fetchone():
                        continue
                    self.db.execute("UPDATE leases SET state='closed',reason='revoked_settled',closed_at=? WHERE id=?",
                                    (self.wall(), l["id"]))
                    if l["request"]:
                        self.db.execute("UPDATE requests SET state='closed' WHERE id=? AND state NOT IN ('closed','cancelled','timed_out','expired')",
                                        (l["request"],))
                    self.event("revoked_lease_settled", device=l["device"], lease=l["id"], request=l["request"],
                               payload={"previous_reason": l["reason"],
                                        "evidence": "lease revoked on observation evidence; no pending operation on its device"})
                seen = set()
                for instance in (observation["instances"] if capacity else []):
                    key = instance["key"]
                    if key in seen:
                        raise ObservationError("duplicate instance")
                    seen.add(key)
                    device = instance.get("device_id")
                    active_ids = {d["id"] for d in self.devices() if d["state"] != "retired"}
                    if device not in active_ids:
                        device = None
                    if not device:
                        matches = [d for d in self.devices() if d["state"] != "retired" and d["kind"] == "emulator" and
                                   ((instance.get("serial") and d["observation"].get("serial") == instance.get("serial")) or
                                    d["spec"].get("avd_name") == instance.get("avd"))]
                        if len(matches) == 1:
                            device = matches[0]["id"]
                    # Replace prepared reservation only after positively identifying same device.
                    owned = bool(device and self.db.execute("SELECT 1 FROM claims WHERE device=? AND state!='foreign'", (device,)).fetchone())
                    if device and not owned:
                        # A registered AVD started elsewhere is still foreign until
                        # its previous user explicitly transfers the running instance.
                        self.db.execute("UPDATE devices SET state='quarantined' WHERE id=? AND state NOT IN ('loaned','preparing','returning')", (device,))
                    if device and owned:
                        self.db.execute("DELETE FROM claims WHERE device=? AND key!=?", (device, key))
                    launch_device = next((d for d in observe_devices
                                          if d["id"] == device and d.get("launch_token")), None)
                    launch_observation = observation.get("devices", {}).get(device, {}) if device else {}
                    launch_operation = (launch_device["launch_token"]
                                        if launch_device and launch_observation.get("launch_state") == "associated"
                                        else None)
                    self.db.execute("INSERT OR REPLACE INTO claims VALUES(?,?,?,?)",
                                    (key, device, "live" if owned else "foreign", launch_operation))
                # Live/foreign observations may disappear; uncertain reservations never do automatically.
                # With capacity untrusted the instance list itself is unusable,
                # so existing claims are left untouched rather than re-derived.
                for c in self.db.execute("SELECT * FROM claims").fetchall():
                    if capacity and c["key"] not in seen and c["state"] in ("live", "foreign"):
                        reclaim = self.db.execute("SELECT 1 FROM operations WHERE device=? AND kind='auto-reclaim' AND state IN ('running','waiting','unknown')", (c["device"],)).fetchone()
                        prepare = self.db.execute("""SELECT 1 FROM operations o JOIN leases l ON l.id=o.lease
                            WHERE o.id=? AND o.device=? AND o.kind='prepare' AND o.state='running'
                            AND o.epoch=? AND o.fence=? AND l.state IN ('reserved','returning')""",
                                                  (c["operation"], c["device"], self.epoch,
                                                   self.device(c["device"])["fence"])).fetchone() if c["operation"] and c["device"] else None
                        if reclaim:
                            self.db.execute("UPDATE claims SET state='uncertain' WHERE key=?", (c["key"],))
                        elif prepare:
                            # Keep the prepare's one slot while a named boot
                            # process briefly disappears between observations.
                            continue
                        else:
                            self.db.execute("DELETE FROM claims WHERE key=?", (c["key"],))
                for d in self.devices():
                    if d["state"] == "retired":
                        continue
                    device_error = device_errors.get(d["id"])
                    if device_error is not None:
                        self._isolate_untrusted(d, device_error)
                        continue
                    self._isolated_devices.pop(d["id"], None)
                    if not capacity and d["kind"] == "emulator":
                        # Emulator identities rest on the global inventory; while
                        # capacity is unknown the last known state stays untouched.
                        # An untrusted tick cannot count as unquarantine evidence.
                        self._unquarantine_passes.pop(d["id"], None)
                        continue
                    obs = observation["devices"].get(d["id"])
                    if obs is None:
                        raise ObservationError("registered identity missing from observation")
                    old = d["observation"]
                    occupied = self.db.execute("SELECT id FROM leases WHERE device=? AND state!='closed'", (d["id"],)).fetchone()
                    changed = bool(old.get("serial")) and (old.get("serial"), old.get("transport"), old.get("identity")) != (obs.get("serial"), obs.get("transport"), obs.get("identity"))
                    state = d["state"]
                    reclaiming = self.db.execute("SELECT 1 FROM operations WHERE device=? AND kind='auto-reclaim' AND state IN ('running','waiting') AND epoch=? AND fence=?", (d["id"], self.epoch, d["fence"])).fetchone()
                    if occupied and changed and d["state"] != "preparing" and not ((d["state"] == "returning" or reclaiming) and obs.get("online") is False):
                        state = "quarantined"
                        self.db.execute("UPDATE leases SET state='revoked',reason='connection_changed' WHERE device=? AND state!='closed'", (d["id"],))
                        self.db.execute("UPDATE devices SET fence=fence+1 WHERE id=?", (d["id"],))
                        self.event("connection_changed", device=d["id"], lease=occupied[0])
                        self._unquarantine_passes.pop(d["id"], None)
                    elif state == "quarantined":
                        # Quarantine is a sticky safety state: automatic release
                        # requires every evidence gate to pass on two consecutive
                        # observation ticks. Any failed gate resets the count.
                        pending = self.db.execute("SELECT 1 FROM operations WHERE device=? AND state IN ('prepared','running','unknown','waiting')", (d["id"],)).fetchone()
                        # A foreign or uncertain claim means the running instance
                        # was never proven ours; that quarantine stays manual.
                        foreign = self.db.execute("SELECT 1 FROM claims WHERE device=? AND state!='live'", (d["id"],)).fetchone()
                        if not occupied and not pending and not foreign and not changed and obs.get("online"):
                            passes = self._unquarantine_passes.get(d["id"], 0) + 1
                            if passes >= 2:
                                self._unquarantine_passes.pop(d["id"], None)
                                state = "available"
                                self.event("auto_unquarantined", device=d["id"], payload={
                                    "passes": passes, "serial": obs.get("serial"),
                                    "transport": obs.get("transport"), "identity": obs.get("identity"),
                                    "evidence": "no open lease, no pending operation, no foreign or uncertain claim, trusted observation, stable identity, device online"})
                            else:
                                self._unquarantine_passes[d["id"]] = passes
                        else:
                            self._unquarantine_passes.pop(d["id"], None)
                    elif not occupied and state not in ("retired", "preparing", "returning"):
                        # A wedged emulator (process alive, transport gone)
                        # is marked booting and stays unschedulable until adb
                        # proves it again; every other device flows normally.
                        state = "available" if obs.get("online") or (d["kind"] == "emulator" and not obs.get("booting")) else "offline"
                    self.db.execute("UPDATE devices SET state=?,observation=?,observed=?,version=version+1 WHERE id=?", (state, json.dumps(obs), self.wall(), d["id"]))
                    if old != obs:
                        self.db.execute("INSERT INTO bindings(device,observation,epoch,at) VALUES(?,?,?,?)", (d["id"], json.dumps(obs), self.epoch, self.wall()))
                        self.event("identity_observed", device=d["id"], payload=obs)
                signature = json.dumps({"observation": observation, "claims": self.count_claims(),
                                        "capacity": capacity, "isolated": self._isolated_devices}, sort_keys=True)
                if signature != self._inventory_signature or self._observation_unknown:
                    self.event("inventory_reconciled", payload={"instances": len(seen), "claims": self.count_claims(),
                                                                "capacity_trusted": capacity,
                                                                "isolated_devices": sorted(self._isolated_devices)})
                self._inventory_signature = signature
            if capacity:
                self._last_instances = observation["instances"]
            self.capacity_trusted = capacity
            # Per-device failures are already quarantined by isolation above, so
            # the rest of the inventory is known and may keep scheduling.
            self.complete = capacity
            if capacity:
                self.last_observation = self.wall()
                self.last_observation_error = None
                self._observation_unknown = False
            else:
                self.last_observation_error = "; ".join(observation.get("capacity_errors") or ["emulator capacity unknown"])
                if not self._observation_unknown:
                    with self.tx():
                        self.event("observation_unknown", payload={"scope": "emulator_capacity", "reason": self.last_observation_error})
                self._observation_unknown = True
        except (ObservationError, OSError, ValueError, KeyError) as exc:
            self.complete = False
            self.capacity_trusted = False
            self.last_observation_error = str(exc) if isinstance(exc, ObservationError) else type(exc).__name__
            if not self._observation_unknown:
                with self.tx():
                    self.event("observation_unknown", payload={"reason": self.last_observation_error})
            self._observation_unknown = True
            return {"complete": False, "reason": "observation_unknown", "claims": self.count_claims()}
        result = {"complete": self.complete, "capacity_trusted": self.capacity_trusted,
                  "isolated_devices": dict(self._isolated_devices),
                  "claims": self.count_claims(), "over_capacity": self.count_claims() > self.capacity}
        if include_observation:
            result["_observation"] = observation
        return result

    def _observation_devices(self):
        """Attach a launch token only to the prepare operation that owns the fence."""
        devices = self.devices()
        for d in devices:
            if d["kind"] != "emulator" or d["state"] == "retired":
                continue
            row = self.db.execute("""SELECT o.id,o.result AS operation_result,
                l.state AS lease_state FROM operations o JOIN leases l ON l.id=o.lease
                WHERE o.device=? AND o.kind='prepare' AND o.state='running'
                AND o.epoch=? AND o.fence=? ORDER BY o.created DESC LIMIT 1""",
                (d["id"], self.epoch, d["fence"])).fetchone()
            if row and row["lease_state"] in ("reserved", "returning"):
                operation_result = json.loads(row["operation_result"] or "{}")
                if not isinstance(operation_result, dict):
                    raise ObservationError("prepare operation launch metadata is invalid")
                launch = operation_result.get("launch")
                if isinstance(launch, dict) and launch.get("id") == row["id"]:
                    d["launch_token"] = row["id"]
        return devices

    def _observe_gated(self, devices, timeout=None):
        # One observation at a time, with the state lock released (external).
        # Concurrent executor jobs therefore never interleave inventory reads;
        # the second observer simply gets a newer snapshot.
        with self._observe_gate:
            if timeout is not None and getattr(self.adapter, "supports_observation_timeout", False):
                return self.adapter.observe(devices, timeout=timeout)
            return self.adapter.observe(devices)

    def _start_gated(self, device):
        # Red line: emulators never start in parallel. Waiting for the gate
        # happens with the state lock released so other devices proceed.
        with self._start_gate:
            self.adapter.start(device)

    def _isolate_untrusted(self, d, reason):
        """Quarantine one device whose observation failed; never the whole pool."""
        self._unquarantine_passes.pop(d["id"], None)
        if self._isolated_devices.get(d["id"]) == reason and d["state"] == "quarantined":
            return
        self._isolated_devices[d["id"]] = reason
        occupied = self.db.execute("SELECT id FROM leases WHERE device=? AND state!='closed'", (d["id"],)).fetchone()
        if occupied:
            self.db.execute("UPDATE leases SET state='revoked',reason='observation_untrusted' WHERE id=?", (occupied["id"],))
        self.db.execute("UPDATE devices SET state='quarantined',fence=fence+1,observed=? WHERE id=?", (self.wall(), d["id"]))
        self.event("device_observation_untrusted", device=d["id"], lease=occupied["id"] if occupied else None,
                   payload={"reason": reason, "isolated": "this device only; other devices remain schedulable"})

    def count_claims(self):
        return self.db.execute("SELECT count(*) FROM claims").fetchone()[0]

    @staticmethod
    def _tags_valid(tags):
        return isinstance(tags, dict) and all(isinstance(k, str) and bool(k.strip()) and isinstance(v, (str, int, float, bool)) and (not isinstance(v, float) or math.isfinite(v)) for k,v in tags.items())

    def borrow(self, borrower, session, key, body, token, owner_pid=None):
        if not all(isinstance(x, str) and x for x in (borrower, session, key, token)) or len(token) < 32:
            raise Fault("identity_and_credential_required")
        if not isinstance(body, dict):
            raise Fault("body_must_be_object")
        if body.get("kind") not in ("physical", "emulator", "any"):
            raise Fault("explicit_kind_required")
        if not self._tags_valid(body.get("requires", {})):
            raise Fault("requires_must_be_scalar_object")
        if set(body) - {"kind", "requires", "device", "task", "queue_timeout"}:
            raise Fault("unsupported_request_fields")
        if body.get("device") is not None and (not isinstance(body["device"], str) or not body["device"].strip()):
            raise Fault("device_must_be_nonempty_string")
        if "task" in body and not isinstance(body["task"], str):
            raise Fault("task_must_be_string")
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        existing = self.db.execute("SELECT * FROM requests WHERE borrower=? AND session=? AND request_key=?", (borrower, session, key)).fetchone()
        if existing:
            if existing["body"] != canonical:
                raise Fault("idempotency_conflict")
            lease = self.db.execute("SELECT token_hash FROM leases WHERE request=?", (existing["id"],)).fetchone()
            # Request credentials are persisted before allocation, including queued requests.
            stored = self.db.execute("SELECT value FROM meta WHERE key=?", ("request_auth:" + existing["id"],)).fetchone()[0]
            if not hmac.compare_digest(stored, digest(token)):
                raise Fault("unauthorized", 4)
            return self.request(existing["id"])
        failed = [role for role, health in self._health().items() if health["state"] == "failed"]
        if failed:
            # A dead maintenance loop cannot reclaim or prepare devices; lending
            # more capacity would strand borrowers. Existing records stay readable
            # above, and returns/renewals remain available.
            raise Fault("maintenance_loop_failed", 6, details={
                "failed_loops": failed,
                "message": "Maintenance loop failed; new borrows are refused until the coordinator is restarted and healthy. Check doctor maintenance status."})
        owner_pid = os.getpid() if owner_pid is None else owner_pid
        try:
            birth = process.identity(owner_pid)
        except process.ProcessUnknown as exc:
            raise Fault("borrower_process_unverifiable", 5) from exc
        if birth is None:
            raise Fault("borrower_process_exited", 5)
        owner = {"pid": owner_pid, "identity": birth}
        req = ident()
        try:
            raw_wait = body.get("queue_timeout", 3600)
            wait = float(raw_wait)
        except (TypeError, ValueError):
            raise Fault("invalid_queue_timeout")
        if isinstance(raw_wait, bool) or not math.isfinite(wait) or wait <= 0 or wait > 86400:
            raise Fault("invalid_queue_timeout")
        with self.tx():
            self.db.execute("INSERT INTO requests(id,borrower,session,request_key,body,state,deadline,created) VALUES(?,?,?,?,?,'queued',?,?)", (req, borrower, session, key, canonical, self.clock()+wait, self.wall()))
            self.db.execute("INSERT INTO meta VALUES(?,?)", ("request_auth:"+req, digest(token)))
            self.db.execute("INSERT INTO meta VALUES(?,?)", ("request_owner:"+req, json.dumps(owner)))
            self.event("request_queued", request=req, payload={"borrower": borrower, "session": session, "task": body.get("task"), "kind": body["kind"]})
        return self.request(req)

    def request(self, req):
        row = self.db.execute("SELECT * FROM requests WHERE id=?", (req,)).fetchone()
        if not row:
            raise Fault("request_not_found")
        out = self.unpack(row)
        out["recorded_state"] = out["state"]
        lease = self.db.execute("SELECT * FROM leases WHERE request=?", (req,)).fetchone()
        out["lease"] = self.lease(lease["id"]) if lease else None
        if lease:
            # Requests own queue scheduling/history; after reservation the lease
            # owns lifecycle status. Never interpret an old 'preparing' as a wait.
            view = out["lease"]
            out["state"] = "preparing" if view["state"] == "reserved" else view["state"]
            if view["state"] == "closed" and row["state"] in ("expired", "failed"):
                out["state"] = row["state"]  # Preserve terminal queue outcomes.
            for key in ("selector", "usable", "reason", "remedy", "attention"):
                out[key] = view.get(key)
            if row["state"] == "failed":
                failed = self.db.execute(
                    "SELECT result FROM operations WHERE lease=? AND kind='prepare' "
                    "AND state='failed' ORDER BY created DESC LIMIT 1",
                    (lease["id"],)).fetchone()
                failure = json.loads(failed[0]) if failed and failed[0] else None
                if failure and failure.get("code") == CredentialPolicyConflict.code:
                    out["state"] = "failed"
                    out["reason"] = failure["code"]
                    out["failure"] = failure
                    out["remedy"] = failure["remedy"]
        out["effective_state"] = out["state"]
        return out

    def auth_request(self, req, token):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", ("request_auth:"+req,)).fetchone()
        if not row or not hmac.compare_digest(row[0], digest(token)):
            raise Fault("unauthorized", 4)

    def find_request(self, borrower, session, key, token):
        """Borrower self-service lookup when the request/lease ID was lost.

        Read-only and authenticated by the borrower's own credential, the same
        boundary as 'request show'; no operator credential is involved.
        """
        if not all(isinstance(x, str) and x for x in (borrower, session, key)):
            raise Fault("borrower_session_and_request_key_required")
        row = self.db.execute("SELECT id FROM requests WHERE borrower=? AND session=? AND request_key=?",
                              (borrower, session, key)).fetchone()
        if not row:
            raise Fault("request_not_found")
        self.auth_request(row["id"], token)
        return self.request(row["id"])

    def _lease_validity(self, row):
        """One authority check for reads and writes; no maintenance side effects."""
        if row["state"] != "active":
            return row["state"], row["reason"]
        device = self.db.execute("SELECT fence FROM devices WHERE id=?", (row["device"],)).fetchone()
        if row["epoch"] != self.epoch or not device or device["fence"] != row["fence"]:
            return "fenced", "lease_fenced"
        if row["deadline"] <= self.clock():
            return "expired", "lease_expired"
        return "active", None

    def auth_lease(self, lease, token, *, current=True):
        row = self.db.execute("SELECT * FROM leases WHERE id=?", (lease,)).fetchone()
        if not row or not hmac.compare_digest(row["token_hash"], digest(token)):
            raise Fault("unauthorized", 4)
        if current and self._lease_validity(row)[0] != "active":
            raise Fault("lease_expired_or_fenced", 4, details={
                "message": "Lease expired or fenced; stop all direct actions and streams. Check lease status and contact the operator if attention is required.",
                "attention": self._attention(row["device"])})
        return row

    def matches(self, d, body):
        return (body["kind"] in ("any", d["kind"]) and
                (not body.get("device") or body["device"] == d["id"]) and
                all(str(d["spec"].get("capabilities", {}).get(k)) == str(v) for k, v in body.get("requires", {}).items()))

    def tick(self):
        """Synchronous maintenance for single-threaded embeddings and tests.

        Runs the bounded control pass and then drains pending device-I/O jobs
        inline. The server runs the two halves on independent threads instead
        (control_tick plus executor workers), so a hung device can never delay
        owner/expiry processing for the rest of the pool. As before, a tick
        already running on another thread makes concurrent tick() calls no-ops.
        """
        if self._tick_active:
            return
        self._tick_active = True
        try:
            self.control_tick()
            while True:
                job = self.next_maintenance_job(timeout=0)
                if job is None:
                    break
                self.run_maintenance_job(job)
        finally:
            self._tick_active = False

    def control_tick(self):
        """Bounded maintenance control loop: durable transitions and intents.

        Never invokes the adapter; every check is a local ledger or kernel
        process query, so the pass stays fast no matter how hung a device is.
        Device I/O intents are enqueued for executor workers.
        """
        if self._tick_running:
            return
        self._tick_running = True
        started = self.clock()
        try:
            self._control()
        except BaseException as exc:
            self._control_health["last_error"] = str(exc) or type(exc).__name__
            raise
        finally:
            self._tick_running = False
        self._control_health.update(state="ok", last_success=self.wall(),
                                    last_duration=self.clock()-started, last_error=None)

    def _enqueue_job(self, kind, target, device=None):
        key = (kind, target)
        with self._job_condition:
            if key in self._pending_keys or key in self._inflight_jobs:
                return
            self._pending_jobs.append({"key": key, "kind": kind, "target": target,
                                       "device": device, "started": None})
            self._pending_keys.add(key)
            self._job_condition.notify_all()

    def next_maintenance_job(self, timeout=0):
        """Claim the next runnable device-I/O job; at most one job per device.

        Never takes the state lock, so workers may wait here without blocking
        requests. Jobs whose device is busy stay queued until it frees up.
        """
        deadline = time.monotonic() + max(0, timeout)
        with self._job_condition:
            while True:
                for job in self._pending_jobs:
                    device = job["device"]
                    if device is None or device not in self._busy_devices:
                        self._pending_jobs.remove(job)
                        self._pending_keys.discard(job["key"])
                        if device is not None:
                            self._busy_devices.add(device)
                        job["started"] = self.wall()
                        self._inflight_jobs[job["key"]] = job
                        return job
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._job_condition.wait(remaining)

    def run_maintenance_job(self, job):
        """Run one claimed job under the single state writer's lock.

        Expected device/ledger faults (ObservationError, Fault, ...) are
        contained per job: handlers already fail the affected device/operation
        closed. Anything unexpected propagates so the owning executor thread
        can mark the loop failed and stop accepting new borrows.
        """
        started = self.clock()
        error = None
        try:
            self._run_job(job)
        except (ObservationError, OSError, ValueError, KeyError, Fault) as exc:
            error = str(exc) or type(exc).__name__
            self._executor_health["last_error"] = error
        finally:
            with self._job_condition:
                self._inflight_jobs.pop(job["key"], None)
                if job["device"] is not None:
                    self._busy_devices.discard(job["device"])
                self._job_condition.notify_all()
        if error is None:
            self._executor_health.update(state="ok", last_success=self.wall(),
                                         last_duration=self.clock()-started, last_error=None)

    def _run_job(self, job):
        kind, target = job["kind"], job["target"]
        if kind == "observe":
            self.reconcile()
        elif kind == "reclaim":
            self._reclaim_expired(target)
        elif kind == "finish-reclaim":
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (target,)).fetchone()
            if not op or op["kind"] != "auto-reclaim" or op["state"] != "waiting" or op["epoch"] != self.epoch:
                return
            self.reconcile()
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (target,)).fetchone()
            if op and op["state"] == "waiting":
                self._finish_reclaim(op)
        elif kind == "finish-return":
            h = self.db.execute("SELECT * FROM handoffs WHERE id=?", (target,)).fetchone()
            if not h or h["ack"] != "stopped" or h["state"] not in ("acknowledged", "awaiting_stop"):
                return
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (h["operation"],)).fetchone()
            l = self.db.execute("SELECT * FROM leases WHERE id=?", (h["lease"],)).fetchone()
            if not op or not l or op["kind"] != "return" or op["epoch"] != self.epoch or h["epoch"] != self.epoch:
                return
            if h["fence"] != self.device(l["device"])["fence"] or l["state"] != "returning":
                return
            with self.tx():
                # Exactly one executor (or the request path) may run a return;
                # the conditional transition is the claim, revalidated above
                # against epoch/fence/lease identity before any device I/O.
                claimed = self.db.execute("UPDATE operations SET state='running' WHERE id=? AND state='waiting'",
                                          (op["id"],)).rowcount
                if claimed:
                    self.db.execute("UPDATE handoffs SET state='acknowledged' WHERE id=? AND state='awaiting_stop'", (h["id"],))
            if not claimed:
                return
            self._finish_return(l, h, op)
        elif kind == "expire-retention":
            self._expire_retained_emulator(target)
        elif kind == "finish-retention":
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (target,)).fetchone()
            if not op or op["kind"] != "emulator-retention-stop" or op["state"] != "waiting" or op["epoch"] != self.epoch:
                return
            self._finish_retention(op)
        elif kind == "allocate":
            r = self.db.execute("SELECT * FROM requests WHERE id=?", (target,)).fetchone()
            if not r or r["state"] != "queued" or r["deadline"] <= self.clock():
                return
            body = json.loads(r["body"])
            # Dispatch is per device under partial trust: unknown global capacity
            # blocks emulator loans only, and untrusted devices are quarantined,
            # never 'available'. Healthy physical devices remain schedulable.
            for d in self.devices():
                if d["state"] != "available" or not self.matches(d, body):
                    continue
                if d["kind"] == "emulator":
                    if not self.capacity_trusted:
                        continue
                    if not d["observation"].get("online") and self.count_claims() >= self.capacity:
                        continue
                with self._job_condition:
                    if d["id"] in self._busy_devices:
                        continue
                    self._busy_devices.add(d["id"])
                    job["device"] = d["id"]
                self._allocate(r, d)
                break
        else:
            self._executor_health["last_error"] = "unknown maintenance job: " + str(kind)

    def _health(self):
        return {"control": self._control_health, "executor": self._executor_health}

    def maintenance_failed(self, role, error):
        """Fail-stop marker set by the supervisor of a dead maintenance thread."""
        if role not in ("control", "executor"):
            raise Fault("unknown_maintenance_role")
        self._health()[role].update(state="failed", last_error=str(error) or type(error).__name__,
                                    failed_at=self.wall())
        try:
            with self.tx():
                self.event("maintenance_loop_failed", payload={"role": role, "error": (str(error) or type(error).__name__)[:500]})
        except sqlite3.Error:
            pass  # The ledger itself may be the failure; the in-memory state still refuses borrows.

    def maintenance_status(self):
        """Maintenance health for doctor: loop liveness, current and oldest work."""
        now = self.wall()
        with self._job_condition:
            in_flight = [{"kind": j["kind"], "target": j["target"], "device": j["device"],
                          "started_utc_epoch": j["started"],
                          "elapsed_seconds": max(0, now-j["started"]) if j["started"] is not None else None}
                         for j in self._inflight_jobs.values()]
            queued = len(self._pending_jobs)
        pending = [{"id": r["id"], "kind": r["kind"], "device": r["device"], "lease": r["lease"],
                    "state": r["state"], "age_seconds": max(0, now-r["created"])}
                   for r in self.db.execute("""SELECT id,kind,device,lease,state,created FROM operations
                        WHERE state IN ('prepared','running','waiting','unknown') ORDER BY created""")]
        return {"control": dict(self._control_health), "executor": {**self._executor_health,
                "in_flight": in_flight, "queued": queued},
                "oldest_pending_operation": pending[0] if pending else None,
                "pending_operations": pending}

    def _check_owners(self):
        rows = self.db.execute("""SELECT r.id,l.id AS lease,l.state FROM requests r
            LEFT JOIN leases l ON l.request=r.id
            WHERE r.state IN ('queued','active','preparing')""").fetchall()
        for row in rows:
            saved = self.db.execute("SELECT value FROM meta WHERE key=?", ("request_owner:"+row['id'],)).fetchone()
            if not saved:
                continue  # Pre-upgrade requests have no provable owner.
            status = process.state(json.loads(saved[0]))
            if status == 'alive':
                continue
            reason = 'borrower_process_' + status
            if not row['lease']:
                with self.tx():
                    self.db.execute("UPDATE requests SET state='cancelled' WHERE id=?", (row['id'],))
                    self.event(reason, request=row['id'])
                continue
            l = self.db.execute("SELECT * FROM leases WHERE id=?", (row['lease'],)).fetchone()
            if l['state'] not in ('active', 'returning'):
                continue
            if l['state'] == 'returning':
                acknowledged = self.db.execute("SELECT 1 FROM handoffs WHERE lease=? AND ack='stopped' AND state!='completed'", (l['id'],)).fetchone()
                if acknowledged:
                    continue  # Existing stopped acknowledgement already owns cleanup.
            d = self.device(l['device'])
            if status == 'unknown' or d['kind'] == 'physical':
                with self.tx():
                    self._quarantine(l, reason)
                continue
            h = self._begin_return(l, reason)
            # Exit is not an attestation about surviving child processes. Always
            # stop the emulator and prove it offline before reusing its capacity.
            with self.tx():
                self.db.execute("UPDATE handoffs SET state='acknowledged',ack='stopped',source=? WHERE id=?",
                                (reason, h['id']))
                self.db.execute("UPDATE operations SET state='waiting' WHERE id=?", (h['operation'],))
                self.event(reason, device=d['id'], lease=l['id'])

    def _control(self):
        self._check_owners()
        now, wall = self.clock(), self.wall()
        clock_adjustment = (wall-self.previous_wall) - (now-self.previous_clock)
        if abs(clock_adjustment) > 5:
            with self.tx():
                for l in self.db.execute("SELECT * FROM leases WHERE state='active'").fetchall():
                    self._quarantine(l, "clock_or_sleep_uncertain")
                # Retention is durably stored in wall time, but within this
                # coordinator lifetime its 30-minute window follows monotonic
                # elapsed time. Rebase through any observed wall-clock jump.
                self.db.execute("UPDATE emulator_retention SET expires_at=expires_at+?", (clock_adjustment,))
                self.event("clock_discontinuity")
        self.previous_clock, self.previous_wall = now, wall
        expired = []
        with self.tx():
            # An abandoned return/cancel handoff is still occupancy, but may be
            # reclaimed at its original deadline if no return action has begun.
            for l in self.db.execute("""SELECT * FROM leases WHERE epoch=? AND deadline<=? AND
                    (state='active' OR (state='returning' AND id IN
                    (SELECT h.lease FROM handoffs h JOIN operations o ON o.id=h.operation
                     WHERE h.state='awaiting_stop' AND o.kind='return' AND o.state='prepared')))""", (self.epoch, now)).fetchall():
                self._quarantine(l, "lease_expired", "expired")
                self.db.execute("UPDATE requests SET state='expired' WHERE id=?", (l["request"],))
                self.db.execute("UPDATE operations SET state='cancelled' WHERE lease=? AND state='prepared'", (l["id"],))
                self.db.execute("UPDATE handoffs SET state='completed' WHERE lease=? AND operation IN (SELECT id FROM operations WHERE state='cancelled')", (l["id"],))
                payload = self._expiry_context(l)
                self.event("lease_expiry_notice", device=l["device"], lease=l["id"], request=l["request"],
                           payload={**payload, "recipients": ["borrower", "operator"],
                                    "message": "Lease expired; stop all direct actions and streams.",
                                    "action": "auto_reclaim" if self.device(l["device"])["kind"] == "emulator" else "manual_intervention_required"})
                expired.append(l["id"])
                d = self.device(l["device"])
                if d["kind"] == "emulator":
                    # Durable auto-reclaim intent, declared in the same
                    # transaction as the expiry transition. The executor runs
                    # the device I/O; the running operation also tells every
                    # later observation that this offline transition is
                    # coordinator-owned (never a connection change), exactly
                    # once per lease, and restart-fenced like any operation.
                    opid = self._operation(d, l, "auto-reclaim")
                    self.db.execute("UPDATE operations SET state='running' WHERE id=?", (opid,))
                    if not self.db.execute("SELECT 1 FROM claims WHERE device=?", (d["id"],)).fetchone():
                        self.db.execute("INSERT INTO claims VALUES(?,?,'uncertain',?)", ("reclaim:"+opid, d["id"], opid))
            for r in self.db.execute("SELECT * FROM requests WHERE state='queued' AND deadline<=?", (now,)).fetchall():
                self.db.execute("UPDATE requests SET state='timed_out' WHERE id=?", (r["id"],))
                self.event("request_timed_out", request=r["id"])
        # Durable transitions are done. Everything below only enqueues bounded
        # device-I/O intents for executor workers; execution rechecks
        # epoch/fence/operation identity when results return. Observation runs
        # before dispatch: refresh first, since uncertainty globally blocks
        # new starts/loans.
        for lid in expired:
            l = self.db.execute("SELECT device FROM leases WHERE id=?", (lid,)).fetchone()
            if l and self.device(l["device"])["kind"] == "emulator":
                self._enqueue_job("reclaim", lid, device=l["device"])
        self._enqueue_job("observe", "inventory")
        for op in self.db.execute("SELECT id,device FROM operations WHERE kind='auto-reclaim' AND state='waiting' AND epoch=?", (self.epoch,)).fetchall():
            self._enqueue_job("finish-reclaim", op["id"], device=op["device"])
        # Resume acknowledged returns after a known stop or another operation
        # ends. Unknown operations still block; lifecycle calls are never replayed.
        pending = self.db.execute("""SELECT h.id,h.lease,h.fence,h.epoch FROM handoffs h JOIN operations o ON o.id=h.operation
            WHERE h.state IN ('acknowledged','awaiting_stop') AND h.ack='stopped' AND o.kind='return'
            AND o.state='waiting' AND o.epoch=?""", (self.epoch,)).fetchall()
        for h in pending:
            l = self.db.execute("SELECT device,state FROM leases WHERE id=?", (h["lease"],)).fetchone()
            if not l or h["fence"] != self.device(l["device"])["fence"] or l["state"] != "returning":
                continue
            self._enqueue_job("finish-return", h["id"], device=l["device"])
        for op in self.db.execute("""SELECT o.id,o.device FROM operations o JOIN devices d ON d.id=o.device
                WHERE o.kind='emulator-retention-stop' AND o.state='waiting' AND o.epoch=?
                AND o.fence=d.fence AND d.state='returning'""", (self.epoch,)).fetchall():
            self._enqueue_job("finish-retention", op["id"], device=op["device"])
        for r in self.db.execute("SELECT id FROM requests WHERE state='queued' ORDER BY seq").fetchall():
            self._enqueue_job("allocate", r["id"])
        for row in self.db.execute("""SELECT r.device FROM emulator_retention r
                JOIN devices d ON d.id=r.device
                WHERE r.expires_at<=? AND d.kind='emulator' AND d.state='available'
                ORDER BY r.expires_at""", (wall,)).fetchall():
            self._enqueue_job("expire-retention", row["device"], device=row["device"])

    def _has_matching_waiter(self, device):
        return any(self.matches(device, json.loads(row["body"]))
                   for row in self.db.execute("SELECT body FROM requests WHERE state='queued' AND deadline>?", (self.clock(),)))

    def _retention_block(self, device, reason):
        with self.tx():
            d = self.device(device)
            if d["state"] != "quarantined":
                self.db.execute("UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?", (device,))
            self.db.execute("UPDATE claims SET state='uncertain' WHERE device=?", (device,))
            self.event("emulator_retention_blocked", device=device, payload={
                "reason": reason, "occupancy_retained": True, "action": "manual_intervention_required"})

    def _expire_retained_emulator(self, device):
        retention = self.db.execute("SELECT expires_at FROM emulator_retention WHERE device=?", (device,)).fetchone()
        d = self.device(device)
        if (not retention or retention["expires_at"] > self.wall() or d["kind"] != "emulator"
                or d["state"] != "available"
                or self.db.execute("SELECT 1 FROM leases WHERE device=? AND state!='closed'", (device,)).fetchone()):
            return
        if self._has_matching_waiter(d):
            return

        inventory = self.reconcile()
        retention = self.db.execute("SELECT expires_at FROM emulator_retention WHERE device=?", (device,)).fetchone()
        d = self.device(device)
        if (not retention or retention["expires_at"] > self.wall() or d["kind"] != "emulator"
                or d["state"] != "available"
                or self.db.execute("SELECT 1 FROM leases WHERE device=? AND state!='closed'", (device,)).fetchone()):
            return
        if self._has_matching_waiter(d):
            return
        if not inventory.get("capacity_trusted") or device in self._isolated_devices:
            return
        if d["observation"].get("online") is False:
            # A complete adapter observation already proves process and transport exit.
            if self.db.execute("SELECT 1 FROM claims WHERE device=?", (device,)).fetchone():
                self._retention_block(device, "offline emulator still has an unresolved capacity claim")
                return
            with self.tx():
                self.db.execute("DELETE FROM emulator_retention WHERE device=?", (device,))
                self.db.execute("UPDATE devices SET state='available',fence=fence+1 WHERE id=?", (device,))
                self.event("emulator_retention_completed", device=device, payload={
                    "offline": True, "process_exit_verified": True, "occupancy_released": True})
            return
        if d["observation"].get("online") is not True:
            return
        if not self.db.execute("SELECT 1 FROM claims WHERE device=? AND state='live'", (device,)).fetchone():
            self._retention_block(device, "online emulator ownership is not proven")
            return
        blocking = self.db.execute("SELECT id FROM operations WHERE device=? AND state IN ('prepared','running','waiting','unknown')", (device,)).fetchone()
        if blocking:
            self._retention_block(device, "unresolved coordinator operation " + blocking["id"])
            return

        with self.tx():
            current = self.db.execute("SELECT expires_at FROM emulator_retention WHERE device=?", (device,)).fetchone()
            d = self.device(device)
            if (not current or current["expires_at"] > self.wall() or d["state"] != "available"
                    or self._has_matching_waiter(d)
                    or self.db.execute("SELECT 1 FROM leases WHERE device=? AND state!='closed'", (device,)).fetchone()):
                return
            self.db.execute("UPDATE devices SET state='returning' WHERE id=?", (device,))
            op = self._operation(d, None, "emulator-retention-stop")
            self.db.execute("UPDATE operations SET state='running' WHERE id=?", (op,))
            self.event("emulator_retention_stop_started", device=device, operation=op,
                       payload={"retained_until": current["expires_at"], "waiters": 0})
        op = self.db.execute("SELECT * FROM operations WHERE id=?", (op,)).fetchone()
        try:
            self.external(self.adapter.stop, d, d["observation"])
            with self.tx():
                self.db.execute("UPDATE operations SET state='waiting',result=? WHERE id=? AND state='running'",
                                ('{"stop_requested":true}', op["id"]))
                self.event("emulator_retention_stop_requested", device=device, operation=op["id"])
            self._finish_retention(self.db.execute("SELECT * FROM operations WHERE id=?", (op["id"],)).fetchone())
        except (ObservationError, OSError, ValueError, Fault) as exc:
            self._retention_failed(op, str(exc) or type(exc).__name__)

    def _finish_retention(self, op):
        try:
            inventory = self.reconcile()
            current = self.db.execute("SELECT * FROM operations WHERE id=?", (op["id"],)).fetchone()
            d = self.device(op["device"])
            retention = self.db.execute("SELECT expires_at FROM emulator_retention WHERE device=?", (d["id"],)).fetchone()
            if (not current or current["kind"] != "emulator-retention-stop" or current["state"] != "waiting"
                    or current["epoch"] != self.epoch or current["fence"] != d["fence"]
                    or d["state"] != "returning" or not retention or retention["expires_at"] > self.wall()):
                return
            if self.db.execute("SELECT 1 FROM leases WHERE device=? AND state!='closed'", (d["id"],)).fetchone():
                return
            if (not inventory.get("capacity_trusted") or d["id"] in self._isolated_devices
                    or d["observation"].get("online") is not False):
                with self.tx():
                    result = {"stop_requested": True, "reason": self.last_observation_error or "emulator process exit pending",
                              "occupancy_retained": True}
                    self.db.execute("UPDATE operations SET result=? WHERE id=? AND state='waiting'", (json.dumps(result), op["id"]))
                return
            if self.db.execute("SELECT 1 FROM claims WHERE device=?", (d["id"],)).fetchone():
                raise ObservationError("residual emulator capacity claim after process exit")
            with self.tx():
                self.db.execute("DELETE FROM emulator_retention WHERE device=?", (d["id"],))
                self.db.execute("UPDATE devices SET state='available',fence=fence+1 WHERE id=?", (d["id"],))
                self.db.execute("UPDATE operations SET state='completed',result=? WHERE id=?",
                                ('{"offline":true,"process_exit_verified":true}', op["id"]))
                self.event("emulator_retention_completed", device=d["id"], operation=op["id"], payload={
                    "offline": True, "process_exit_verified": True, "occupancy_released": True})
        except (ObservationError, OSError, ValueError, KeyError, Fault) as exc:
            self._retention_failed(op, str(exc) or type(exc).__name__)

    def _retention_failed(self, op, reason):
        with self.tx():
            self.db.execute("UPDATE operations SET state='unknown',result=? WHERE id=?", (
                json.dumps({"reason": reason, "occupancy_retained": True}), op["id"]))
            self.db.execute("UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?", (op["device"],))
            self.db.execute("UPDATE claims SET state='uncertain' WHERE device=?", (op["device"],))
            self.event("emulator_retention_failed", device=op["device"], operation=op["id"], payload={
                "reason": reason, "occupancy_retained": True, "action": "manual_intervention_required"})

    def _quarantine(self, l, reason, state="revoked"):
        self.db.execute("UPDATE leases SET state=?,reason=? WHERE id=?", (state, reason, l["id"]))
        self.db.execute("UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?", (l["device"],))
        self.event(reason, lease=l["id"], device=l["device"], payload={"stop_required": True})

    def _expiry_context(self, l):
        r = self.db.execute("SELECT body FROM requests WHERE id=?", (l["request"],)).fetchone()
        return {"borrower": l["borrower"], "session": l["session"],
                "task": json.loads(r[0]).get("task"), "reason": "lease_expired",
                "previous_reason": l["reason"]}

    def _reclaim_current(self, op):
        l = self.db.execute("SELECT * FROM leases WHERE id=?", (op["lease"],)).fetchone()
        d = self.device(op["device"])
        current = self.db.execute("SELECT * FROM operations WHERE id=?", (op["id"],)).fetchone()
        if (not l or l["state"] != "expired" or l["reason"] != "lease_expired" or
                l["epoch"] != self.epoch or l["deadline"] > self.clock() or
                d["state"] != "quarantined" or d["fence"] != op["fence"] or
                op["epoch"] != self.epoch or current["state"] not in ("running", "waiting")):
            raise ObservationError("auto reclaim ownership changed")
        blocking = [r[0] for r in self.db.execute("SELECT id FROM operations WHERE device=? AND id!=? AND state IN ('prepared','running','waiting','unknown') ORDER BY created", (d["id"], op["id"]))]
        if blocking:
            raise ObservationError("old coordinator operations need attestation: " + ",".join(blocking))
        return l, d

    def _reclaim_failed(self, op, reason):
        # Never retry an unknown lifecycle action; retain its reservation even
        # when a subsequent observation happens to find no process.
        with self.tx():
            self.db.execute("UPDATE operations SET state='unknown',result=? WHERE id=?", (json.dumps({"reason": reason, "occupancy_retained": True}), op["id"]))
            self.db.execute("UPDATE claims SET state='uncertain' WHERE device=?", (op["device"],))
            l = self.db.execute("SELECT * FROM leases WHERE id=?", (op["lease"],)).fetchone()
            self.event("auto_reclaim_failed", device=op["device"], lease=op["lease"], operation=op["id"],
                       payload={**self._expiry_context(l), "failure_reason": reason, "action": "manual_intervention_required", "occupancy_retained": True})

    def _reclaim_expired(self, lid):
        l = self.db.execute("SELECT * FROM leases WHERE id=?", (lid,)).fetchone()
        d = self.device(l["device"])
        # Re-read after external observation: a renewal/return is never a hint
        # authorizing a stop. Only this epoch's durably expired lease with its
        # declared (control-tick) reclaim operation qualifies.
        if l["state"] != "expired" or l["reason"] != "lease_expired" or l["epoch"] != self.epoch or d["kind"] != "emulator":
            return
        op = self.db.execute("""SELECT * FROM operations WHERE lease=? AND kind='auto-reclaim'
                AND state='running' AND epoch=?""", (lid, self.epoch)).fetchone()
        if not op:
            return  # Already executed, superseded, or fenced by a restart.
        try:
            inventory = self.reconcile(timeout=90)
            l, d = self._reclaim_current(op)
            if not inventory["complete"]:
                # The destructive gate uses this call's applied observation,
                # never a last-applied flag from before a superseded snapshot.
                raise ObservationError("inventory unknown before stop: " + str(self.last_observation_error))
            if d["observation"].get("online") is True:
                self.external(self.adapter.stop, d, d["observation"])
                self._reclaim_current(op)
            elif d["observation"].get("online") is not False or d["observation"].get("booting"):
                # A live process without an adb transport is wedged, never
                # proven stopped; reclaim waits for real process exit.
                raise ObservationError("emulator offline state unproven")
            with self.tx():
                self.db.execute("UPDATE operations SET state='waiting',result=? WHERE id=?", ('{"stop_requested":true}', op["id"]))
                self.event("auto_reclaim_stop_requested", device=d["id"], lease=lid, request=l["request"], operation=op["id"], payload=self._expiry_context(l))
            self.reconcile()
            self._finish_reclaim(op)
        except (ObservationError, OSError, ValueError, KeyError) as exc:
            self._reclaim_failed(op, str(exc))

    def _finish_reclaim(self, op):
        try:
            l, d = self._reclaim_current(op)
            if not self.complete or d["observation"].get("online") is not False or d["observation"].get("booting"):
                reason = self.last_observation_error or "emulator process exit pending"
                with self.tx():
                    result = {"stop_requested": True, "reason": reason, "occupancy_retained": True}
                    old = self.db.execute("SELECT result FROM operations WHERE id=?", (op["id"],)).fetchone()[0]
                    self.db.execute("UPDATE operations SET state='waiting',result=? WHERE id=?", (json.dumps(result), op["id"]))
                    if old != json.dumps(result):
                        self.event("auto_reclaim_pending", device=d["id"], lease=l["id"], operation=op["id"], payload=result)
                return
            # A complete adapter observation proves process/transport agreement,
            # not merely adb offline. Any remaining instance claim blocks closure.
            if self.db.execute("SELECT 1 FROM claims WHERE device=? AND state IN ('live','foreign')", (d["id"],)).fetchone():
                raise ObservationError("residual emulator instance")
            with self.tx():
                self.db.execute("UPDATE leases SET state='closed',closed_at=? WHERE id=?", (self.wall(), l["id"]))
                self.db.execute("UPDATE requests SET state='expired' WHERE id=?", (l["request"],))
                self.db.execute("UPDATE devices SET state='available',fence=fence+1 WHERE id=?", (d["id"],))
                self.db.execute("DELETE FROM claims WHERE device=?", (d["id"],))
                self.db.execute("UPDATE operations SET state='completed',result=? WHERE id=?", ('{"offline":true,"process_exit_verified":true}', op["id"]))
                self.event("auto_reclaim_completed", device=d["id"], lease=l["id"], request=l["request"], operation=op["id"],
                           payload={**self._expiry_context(l), "offline": True, "process_exit_verified": True, "occupancy_released": True})
        except (ObservationError, OSError, ValueError) as exc:
            self._reclaim_failed(op, str(exc))

    def _operation(self, d, l, kind):
        op = ident()
        self.db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)", (op, d["id"], l["id"] if l else None, kind, "prepared", self.epoch, d["fence"], json.dumps(d["observation"]), None, self.wall()))
        self.event("operation_prepared", device=d["id"], lease=l["id"] if l else None, operation=op, payload={"kind": kind})
        return op

    @staticmethod
    def _launch_registration(spec):
        return {key: spec.get(key) for key in ("avd_name", "avd_path", "avd_identity", "sdk_root")}

    def _prepare_authority(self, op, lease, device, request, epoch, fence, registration):
        with self.locked():
            own = self.db.execute("SELECT * FROM operations WHERE id=?", (op,)).fetchone()
            current = self.db.execute("SELECT * FROM leases WHERE id=?", (lease,)).fetchone()
            request_row = self.db.execute("SELECT state FROM requests WHERE id=?", (request,)).fetchone()
            d = self.device(device)
            if (not own or not current or not request_row or own["kind"] != "prepare"
                    or own["device"] != device or own["lease"] != lease
                    or own["epoch"] != epoch or epoch != self.epoch
                    or own["fence"] != fence or current["epoch"] != epoch
                    or current["fence"] != fence or d["fence"] != fence
                    or self._launch_registration(d["spec"]) != registration):
                return "stale"
            if current["state"] == "returning" or d["state"] == "returning":
                return "returning"
            if (own["state"] != "running" or current["state"] != "reserved"
                    or d["state"] != "preparing" or request_row["state"] != "preparing"):
                return "stale"
            return "active"

    def _record_launch_outcome(self, op, state, *, executed=None, completed=None, reason=None):
        with self.tx():
            row = self.db.execute("SELECT result FROM operations WHERE id=?", (op,)).fetchone()
            if not row:
                return
            result = json.loads(row["result"] or "{}")
            launch = result.setdefault("launch", {})
            launch["state"] = state
            if executed is not None:
                launch["executed"] = executed
            if completed is not None:
                launch["completed"] = completed
            if reason:
                launch["reason"] = reason[:500]
            self.db.execute("UPDATE operations SET result=? WHERE id=?", (json.dumps(result), op))

    def _wait_for_launch_ready(self, op, lease, device, request, epoch, fence, registration,
                               launch_returned_at, start_completed):
        deadline = time.monotonic() + self.boot_observation_seconds
        last_reason = "emulator readiness timeout"
        while True:
            authority = self._prepare_authority(op, lease, device, request, epoch, fence, registration)
            if authority != "active":
                return authority, None, last_reason
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None, last_reason
            inventory = self.reconcile(timeout=remaining, include_observation=True)
            observation = inventory.get("_observation")
            authority = self._prepare_authority(op, lease, device, request, epoch, fence, registration)
            if authority != "active":
                return authority, None, last_reason
            current = observation.get("devices", {}).get(device) if observation else None
            if (not start_completed and current
                    and current.get("launch_state") == "absent"):
                return "unproven", None, "start outcome unknown; child process may remain"
            if inventory.get("capacity_trusted") and current and current.get("launch_state") == "associated":
                d = self.device(device)
                if current.get("online"):
                    probe = getattr(self.adapter, "ready", None) or self.adapter.healthy
                    try:
                        if getattr(self.adapter, "supports_readiness_timeout", False):
                            ready = self.external(probe, d, current,
                                                  max(0.01, deadline-time.monotonic()))
                        else:
                            ready = self.external(probe, d, current)
                    except (ObservationError, OSError, ValueError) as exc:
                        last_reason = str(exc) or type(exc).__name__
                        ready = False
                    if ready:
                        authority = self._prepare_authority(op, lease, device, request,
                                                           epoch, fence, registration)
                        return ("ready", current, None) if authority == "active" else (authority, None, last_reason)
            elif (inventory.get("capacity_trusted") and current
                  and current.get("launch_state") == "absent" and start_completed
                  and time.monotonic()-launch_returned_at >= self.boot_absence_grace_seconds):
                return "timeout", None, "startup ended without a target emulator"
            elif current and current.get("launch_state") == "unknown":
                last_reason = current.get("reason", "startup process identity unknown")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None, last_reason
            time.sleep(min(self.boot_observation_interval, remaining))

    def _confirm_start_absent(self, op, lease, device, request, epoch, fence, registration, *,
                              start_completed, reason):
        if not start_completed:
            return False
        for sample in range(2):
            if self._prepare_authority(op, lease, device, request, epoch, fence, registration) != "active":
                return False
            inventory = self.reconcile(timeout=5, include_observation=True)
            observation = inventory.get("_observation")
            if not inventory.get("capacity_trusted") or not observation:
                return False
            target = observation.get("devices", {}).get(device, {})
            d = self.device(device)
            if (target.get("launch_state") != "absent" or target.get("online")
                    or d["spec"].get("avd_name") in {i.get("avd") for i in observation.get("instances", [])}
                    or d["id"] in observation.get("device_errors", {})):
                return False
            quiescence_probe = getattr(self.adapter, "launch_quiescent", None)
            if quiescence_probe is None:
                return False
            try:
                if getattr(self.adapter, "supports_launch_quiescence_timeout", False):
                    quiescent = self.external(quiescence_probe, d, op, 5)
                else:
                    quiescent = self.external(quiescence_probe, d, op)
            except (ObservationError, OSError, ValueError):
                return False
            if not quiescent:
                return False
            if sample == 0:
                time.sleep(min(0.25, self.boot_observation_interval))
        with self.locked():
            with self.tx():
                own = self.db.execute("SELECT * FROM operations WHERE id=?", (op,)).fetchone()
                current = self.db.execute("SELECT * FROM leases WHERE id=?", (lease,)).fetchone()
                request_row = self.db.execute("SELECT state FROM requests WHERE id=?", (request,)).fetchone()
                d = self.device(device)
                if (not own or not current or not request_row or own["kind"] != "prepare"
                        or own["device"] != device or own["lease"] != lease
                        or own["state"] != "running" or own["epoch"] != self.epoch
                        or own["epoch"] != epoch or current["epoch"] != epoch
                        or own["fence"] != fence or current["fence"] != fence
                        or d["fence"] != fence or current["state"] != "reserved"
                        or d["state"] != "preparing" or request_row["state"] != "preparing"
                        or self._launch_registration(d["spec"]) != registration
                        or not self.capacity_trusted):
                    return False
                claims = self.db.execute("SELECT * FROM claims WHERE device=?", (device,)).fetchall()
                if (len(claims) != 1 or
                        not (claims[0]["key"] == "reservation:"+op or claims[0]["operation"] == op)):
                    return False
                if self.db.execute("SELECT 1 FROM leases WHERE device=? AND state!='closed' AND id!=?",
                                   (device, lease)).fetchone():
                    return False
                if self.db.execute("""SELECT 1 FROM operations WHERE device=? AND id!=?
                    AND state IN ('prepared','running','waiting','unknown')""", (device, op)).fetchone():
                    return False
                result = {"reason": reason[:500], "startup_ended": True,
                          "inventory_trusted": True, "target_absent": True}
                self.db.execute("UPDATE operations SET state='failed',result=? WHERE id=?",
                                (json.dumps(result), op))
                self.db.execute("UPDATE requests SET state='failed' WHERE id=?", (request,))
                self.db.execute("UPDATE leases SET state='closed',reason='preparation_failed',closed_at=? WHERE id=?",
                                (self.wall(), lease))
                self.db.execute("UPDATE devices SET state='available',fence=fence+1 WHERE id=? AND fence=?",
                                (device, fence))
                self.db.execute("DELETE FROM claims WHERE device=? AND (key=? OR operation=?)",
                                (device, "reservation:"+op, op))
                self.event("prepare_failed_released", device=device, lease=lease,
                           request=request, operation=op, payload=result)
                return True

    def _allocate(self, r, d):
        # Snapshot rows from FIFO scan are only hints; authority is checked under
        # the state lock immediately before the reservation transaction.
        current_request = self.db.execute("SELECT * FROM requests WHERE id=?", (r["id"],)).fetchone()
        d = self.device(d["id"])
        if not current_request or current_request["state"] != "queued" or current_request["deadline"] <= self.clock() or d["state"] != "available":
            return
        if self.db.execute("SELECT 1 FROM leases WHERE device=? AND state!='closed'", (d["id"],)).fetchone():
            return
        if d["kind"] == "emulator" and not self.capacity_trusted:
            # Global emulator capacity unknown: never loan or start an emulator.
            return
        if d["id"] in self._isolated_devices:
            return
        if d["kind"] == "emulator" and not d["observation"].get("online") and self.count_claims() >= self.capacity:
            return
        r = current_request
        lid = ident()
        needs_start = d["kind"] == "emulator" and not d["observation"].get("online")
        with self.tx():
            self.db.execute("UPDATE devices SET state='preparing',fence=fence+1 WHERE id=?", (d["id"],))
            self.db.execute("DELETE FROM emulator_retention WHERE device=?", (d["id"],))
            d = self.device(d["id"])
            token_hash = self.db.execute("SELECT value FROM meta WHERE key=?", ("request_auth:"+r["id"],)).fetchone()[0]
            now = self.clock()
            self.db.execute("INSERT INTO leases VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (lid, r["id"], d["id"], r["borrower"], r["session"], token_hash, d["fence"], self.epoch, "reserved", now, now, now+TTL, now+MAX_LEASE, None, None))
            self.db.execute("UPDATE requests SET state='preparing' WHERE id=?", (r["id"],))
            op = self._operation(d, {"id": lid}, "prepare")
            self.db.execute("UPDATE operations SET state='running' WHERE id=?", (op,))
            if needs_start:
                self.db.execute("INSERT INTO claims VALUES(?,?,?,?)", ("reservation:"+op, d["id"], "reserved", op))
                registration = self._launch_registration(d["spec"])
                self.db.execute("UPDATE operations SET result=? WHERE id=?",
                                (json.dumps({"launch": {"id": op, "state": "reserved",
                                                       "registration": registration}}), op))
                epoch, fence = self.epoch, d["fence"]
        try:
            if needs_start:
                d["launch_token"] = op
                start_completed = False
                start_error = None
                try:
                    self.external(self._start_gated, d)
                except (ObservationError, OSError, ValueError) as exc:
                    start_completed = bool(getattr(exc, "launch_completed", False))
                    start_error = str(exc) or type(exc).__name__
                    self._record_launch_outcome(op, "failed", executed=getattr(exc, "launch_executed", None),
                                                completed=start_completed, reason=start_error)
                else:
                    start_completed = True
                    self._record_launch_outcome(op, "returned", executed=True, completed=True)
                launch_returned_at = time.monotonic()
                status, launch_observation, wait_reason = self.external(
                    self._wait_for_launch_ready, op, lid, d["id"], r["id"], epoch,
                    fence, registration, launch_returned_at, start_completed)
                # The wait ran without the state lock. Re-read its authority
                # after external() reacquires the lock before acting on the
                # readiness result or handing cleanup to a return.
                authority = self._prepare_authority(op, lid, d["id"], r["id"], epoch,
                                                    fence, registration)
                if authority != "active":
                    status = authority
                if status == "returning":
                    self.fail_operation(op, lid, d["id"], "preparation superseded by return", ended=True)
                    return
                if status != "ready":
                    reason = start_error or wait_reason or "emulator readiness timeout"
                    if status == "timeout" and self._confirm_start_absent(
                            op, lid, d["id"], r["id"], epoch, fence, registration,
                            start_completed=start_completed, reason=reason):
                        return
                    if self._prepare_authority(op, lid, d["id"], r["id"], epoch, fence,
                                               registration) == "returning":
                        self.fail_operation(op, lid, d["id"], "preparation superseded by return", ended=True)
                        return
                    self.fail_operation(op, lid, d["id"], reason, ended=False, return_owner=True)
                    return
                d = self.device(d["id"])
                if d["id"] in self._isolated_devices or not self.capacity_trusted:
                    self.fail_operation(op, lid, d["id"], "preparation observation untrusted",
                                        ended=False, return_owner=True)
                    return
            else:
                inventory = self.reconcile()
                d = self.device(d["id"])
                if d["id"] in self._isolated_devices:
                    raise ObservationError("preparation observation untrusted")
            prepared = self.external(self.adapter.prepare, d, d["observation"])
            if not prepared.get("healthy"):
                raise ObservationError("preparation health unknown")
            with self.tx():
                # Slow preparation may race cancellation; revalidate authoritative rows.
                current = self.db.execute("SELECT * FROM leases WHERE id=?", (lid,)).fetchone()
                if current["state"] != "reserved" or current["fence"] != self.device(d["id"])["fence"] or self.device(d["id"])["state"] != "preparing" or self.db.execute("SELECT state FROM requests WHERE id=?", (r["id"],)).fetchone()[0] != "preparing":
                    # Preparation returned successfully, so no coordinator work
                    # remains even if cancellation prevented granting the lease.
                    self.db.execute("UPDATE operations SET state='completed',result=? WHERE id=?",
                                    (json.dumps({**prepared, "grant_suppressed": True}), op))
                    self.event("preparation_grant_suppressed", device=d["id"], lease=lid, operation=op)
                    return
                self.db.execute("UPDATE leases SET state='active',start=?,heartbeat=?,deadline=?,maximum=? WHERE id=?", (self.clock(), self.clock(), self.clock()+TTL, self.clock()+MAX_LEASE, lid))
                self.db.execute("UPDATE requests SET state='active' WHERE id=?", (r["id"],))
                self.db.execute("UPDATE devices SET state='loaned' WHERE id=?", (d["id"],))
                self.db.execute("UPDATE operations SET state='completed',result=? WHERE id=?", (json.dumps(prepared), op))
                self.event("lease_active", device=d["id"], lease=lid, request=r["id"], operation=op, payload={"selector": d["observation"], "preparation": prepared, "baseline": "retained; not clean-certified"})
        except CredentialPolicyConflict as exc:
            self.fail_operation(op, lid, d["id"], str(exc), ended=True,
                                terminal_failure=exc.result())
        except (ObservationError, OSError, ValueError) as exc:
            self.fail_operation(op, lid, d["id"], str(exc) if isinstance(exc, ObservationError) else type(exc).__name__,
                                ended=isinstance(exc, VerificationError), return_owner=True)

    def fail_operation(self, op, lease, device, reason, *, ended=False,
                       terminal_failure=None, return_owner=False):
        with self.tx():
            own = self.db.execute("SELECT * FROM operations WHERE id=?", (op,)).fetchone()
            current = self.db.execute("SELECT * FROM leases WHERE id=?", (lease,)).fetchone()
            if not own or not current or current["state"] == "closed" or own["fence"] != self.device(device)["fence"]:
                self.db.execute("UPDATE operations SET state='unknown',result=? WHERE id=?", (json.dumps({"reason": reason, "stale_completion": True}), op))
                self.event("stale_operation_completion", device=device, lease=lease, operation=op)
                return
            if terminal_failure and current["state"] == "reserved" and own["kind"] == "prepare":
                # This failure was detected before any wake action. It is safe
                # to close the ungranted lease and make the physical device
                # available; this is a known precondition, not an unknown action.
                self.db.execute("UPDATE operations SET state='failed',result=? WHERE id=?",
                                (json.dumps(terminal_failure), op))
                self.db.execute("UPDATE leases SET state='closed',reason=?,closed_at=? WHERE id=?",
                                (terminal_failure["code"], self.wall(), lease))
                self.db.execute("UPDATE requests SET state='failed' WHERE id=?", (current["request"],))
                state = "available" if self.device(device)["observation"].get("online") else "offline"
                self.db.execute("UPDATE devices SET state=? WHERE id=?", (state, device))
                self.db.execute("DELETE FROM claims WHERE key=?", ("reservation:"+op,))
                self.event("operation_failed", device=device, lease=lease, operation=op,
                           payload=terminal_failure)
                return
            self.db.execute("UPDATE operations SET state=?,result=? WHERE id=?",
                            ("failed" if ended else "unknown", json.dumps({"reason": reason}), op))
            if return_owner and current["state"] == "returning":
                self.db.execute("UPDATE operations SET state='failed',result=? WHERE id=?",
                                (json.dumps({"reason": reason, "prepare_ended": True,
                                             "delegated_to_return": True}), op))
                self.event("operation_failed", device=device, lease=lease, operation=op,
                           payload={"reason": reason, "delegated_to_return": True})
                return
            if ended and current["state"] == "returning":
                # The waiting return can now verify health/exit itself. Retain its
                # fence and the borrower's existing stopped acknowledgement.
                self.event("operation_failed", device=device, lease=lease, operation=op, payload={"reason": reason})
                return
            self.db.execute("UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?", (device,))
            self.db.execute("UPDATE leases SET state='revoked',reason='operation_unknown' WHERE id=?", (lease,))
            self.db.execute("UPDATE claims SET state='uncertain' WHERE device=?", (device,))
            self.event("operation_failed" if ended else "operation_unknown", device=device, lease=lease, operation=op, payload={"reason": reason})

    def renew(self, lease, token):
        l = self.auth_lease(lease, token)
        deadline = min(self.clock()+TTL, l["maximum"])
        if deadline <= self.clock():
            raise Fault("maximum_lease_reached", 4)
        with self.tx():
            self.db.execute("UPDATE leases SET heartbeat=?,deadline=? WHERE id=?", (self.clock(), deadline, lease))
            self.event("lease_renewed", lease=lease, device=l["device"])
        return self.lease(lease)

    def lease(self, lease):
        row = self.db.execute("SELECT * FROM leases WHERE id=?", (lease,)).fetchone()
        if not row:
            raise Fault("lease_not_found")
        out = self.unpack(row)
        body = self.db.execute("SELECT body FROM requests WHERE id=?", (row["request"],)).fetchone()
        task = json.loads(body[0]).get("task") if body else None
        out["task"] = task if isinstance(task, str) else ""
        out["recorded_state"] = row["state"]
        out["state"], out["reason"] = self._lease_validity(row)
        pending = self.db.execute("SELECT * FROM handoffs WHERE lease=? AND state!='completed'", (lease,)).fetchone()
        if out["state"] == "active" and pending:
            out["state"], out["reason"] = "recovering", "recovery_handoff_pending"
        out["effective_state"] = out["state"]
        out["usable"] = out["state"] == "active"
        if row["state"] == "closed" and row["device"] is None:
            archived = self.db.execute("SELECT value FROM meta WHERE key=?", ("lease_device:"+lease,)).fetchone()
            if archived:
                out["device"] = archived[0]
        out["selector"] = self.device(row["device"])["observation"] if out["usable"] else {}
        out["remaining_seconds"] = max(0, row["deadline"] - self.clock()) if self._lease_validity(row)[0] == "active" else 0
        out["deadline_utc"] = datetime.fromtimestamp(self.wall()+out["remaining_seconds"], timezone.utc).isoformat() if out["remaining_seconds"] else None
        for key in ("start", "heartbeat", "deadline", "maximum"):
            out[key+"_monotonic"] = out.pop(key)
        out["renewal_required"] = False
        saved = self.db.execute("SELECT value FROM meta WHERE key=?", ("request_owner:"+row['request'],)).fetchone()
        out["owner_process"] = json.loads(saved[0]) if saved else None
        out["automatic_return"] = "stop_emulator; physical_requires_attestation" if saved else "unavailable_without_owner"
        out["attention"] = self._attention(row["device"]) if row["state"] != "closed" else None
        out["remedy"] = None
        if out["state"] in ("expired", "fenced", "revoked", "returning"):
            out["remedy"] = "Stop all direct actions/streams; return LEASE_ID --stopped. Ask the operator to verify unknown coordinator operations if quarantined."
        elif out["state"] == "recovering":
            out["remedy"] = "Pause direct actions; acknowledge handoff " + pending["id"] + " --state paused; continue only after resume_permitted=true."
        elif out["state"] == "closed":
            out["remedy"] = "This loan ended; discard its selector and use a fresh request key for a new loan."
        return out

    def cancel(self, req, token):
        self.auth_request(req, token)
        r = self.request(req)
        if r["lease"] and r["lease"]["state"] != "closed":
            return self.return_lease(r["lease"]["id"], token, "request_cancelled")
        with self.tx():
            self.db.execute("UPDATE requests SET state='cancelled' WHERE id=? AND state='queued'", (req,))
            self.event("request_cancelled", request=req)
        return self.request(req)

    def return_lease(self, lease, token, reason):
        l = self.auth_lease(lease, token, current=False)
        return self._begin_return(l, reason)

    def _begin_return(self, l, reason):
        lease = l["id"]
        if l["state"] == "closed":
            return self.lease(lease)
        if self.db.execute("SELECT 1 FROM operations WHERE lease=? AND kind='auto-reclaim' AND state IN ('running','waiting')", (lease,)).fetchone():
            raise Fault("auto_reclaim_in_progress", 5)
        old = self.db.execute("SELECT * FROM handoffs WHERE lease=? AND state!='completed' AND operation IN (SELECT id FROM operations WHERE kind='return')", (lease,)).fetchone()
        if old and old["epoch"] == self.epoch and old["fence"] == self.device(l["device"])["fence"]:
            return dict(old)
        d = self.device(l["device"])
        with self.tx():
            self.db.execute("UPDATE operations SET state='cancelled' WHERE lease=? AND state='prepared' AND kind IN ('wake','close-system-anr')", (lease,))
            self.db.execute("UPDATE handoffs SET state='completed' WHERE lease=? AND operation IN (SELECT id FROM operations WHERE state='cancelled')", (lease,))
            self.db.execute("UPDATE leases SET state='returning',reason=? WHERE id=?", (reason, lease))
            self.db.execute("UPDATE devices SET state='returning' WHERE id=?", (d["id"],))
            op = self._operation(d, l, "return")
            hid = ident()
            self.db.execute("INSERT INTO handoffs VALUES(?,?,?,?,?,'awaiting_stop',NULL,NULL,?)", (hid, lease, op, d["fence"], self.epoch, self.wall()))
            self.event("stop_requested", device=d["id"], lease=lease, operation=op, payload={"handoff_id": hid, "reason": reason})
        return dict(self.db.execute("SELECT * FROM handoffs WHERE id=?", (hid,)).fetchone())

    def recover(self, lease, token, kind):
        l = self.auth_lease(lease, token)
        if kind not in ("wake", "close-system-anr"):
            raise Fault("unsupported_recovery")
        pending = self.db.execute("SELECT h.*,o.kind FROM handoffs h JOIN operations o ON o.id=h.operation WHERE h.lease=? AND h.state!='completed'", (lease,)).fetchone()
        if pending:
            if pending["kind"] == kind and pending["epoch"] == self.epoch and pending["fence"] == l["fence"]:
                return {k: pending[k] for k in pending.keys() if k != "kind"}
            raise Fault("handoff_already_pending", 5, details={"handoff_id": pending["id"], "operation_id": pending["operation"]})
        recent = self.db.execute("SELECT count(*) FROM operations WHERE device=? AND kind IN ('wake','close-system-anr') AND created>?", (l["device"], self.wall()-300)).fetchone()[0]
        if recent >= 3:
            with self.tx():
                self._quarantine(l, "recovery_budget_exhausted")
            raise Fault("recovery_budget_exhausted", 5)
        d = self.device(l["device"])
        with self.tx():
            op = self._operation(d, l, kind)
            hid = ident()
            self.db.execute("INSERT INTO handoffs VALUES(?,?,?,?,?,'awaiting_pause',NULL,NULL,?)", (hid, lease, op, l["fence"], self.epoch, self.wall()))
            self.event("pause_requested", device=d["id"], lease=lease, operation=op, payload={"handoff_id": hid, "test_interval": "interrupted/unknown if ANR"})
        return dict(self.db.execute("SELECT * FROM handoffs WHERE id=?", (hid,)).fetchone())

    def acknowledge(self, hid, token, state, source="borrower cooperative attestation"):
        h = self.db.execute("SELECT * FROM handoffs WHERE id=?", (hid,)).fetchone()
        if not h:
            raise Fault("handoff_not_found")
        l = self.auth_lease(h["lease"], token, current=False)
        if h["state"] == "completed":
            saved = self.db.execute("SELECT value FROM meta WHERE key=?", ("recovery_result:"+hid,)).fetchone()
            later = self.db.execute("SELECT 1 FROM handoffs WHERE lease=? AND rowid>(SELECT rowid FROM handoffs WHERE id=?)", (h["lease"], hid)).fetchone()
            if (saved and state == h["ack"] and not later and self._lease_validity(l)[0] == "active"
                    and h["epoch"] == self.epoch and h["fence"] == l["fence"]):
                return json.loads(saved[0])
            return {**dict(h), "resume_permitted": False, "selector": {}, "reason": "recovery_superseded" if saved else "historical_acknowledgement_only"}
        if h["state"] == "acknowledged":
            return {"state": "in_progress", "operation_id": h["operation"]}
        if h["epoch"] != self.epoch or h["fence"] != self.device(l["device"])["fence"]:
            raise Fault("handoff_fenced", 4)
        op = self.db.execute("SELECT * FROM operations WHERE id=?", (h["operation"],)).fetchone()
        required = "stopped" if op["kind"] == "return" else "paused"
        if state != required:
            raise Fault("acknowledgement_requires_"+required)
        if required == "paused":
            self.auth_lease(l["id"], token)
        with self.tx():
            self.db.execute("UPDATE handoffs SET ack=?,source=?,state='acknowledged' WHERE id=?", (state, source, hid))
            self.db.execute("UPDATE operations SET state='running' WHERE id=?", (op["id"],))
            self.event("handoff_acknowledged", lease=l["id"], device=l["device"], operation=op["id"], payload={"state": state, "source": source, "physical_exclusion": "cooperative only"})
        if required == "stopped":
            h = self.db.execute("SELECT * FROM handoffs WHERE id=?", (hid,)).fetchone()
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (op["id"],)).fetchone()
            return self._finish_return(l, h, op)
        d = self.device(l["device"])
        try:
            inventory = self.reconcile()
            self.auth_lease(l["id"], token)
            d = self.device(d["id"])
            if not inventory["complete"]:
                raise ObservationError("inventory unknown")
            result = self.external(self.adapter.recover, d, d["observation"], op["kind"])
            self.auth_lease(l["id"], token)
            response = {"state": "completed", "resume_permitted": True, "operation_id": op["id"],
                        "selector": d["observation"], "result": result}
            with self.tx():
                self.db.execute("UPDATE operations SET state='completed',result=? WHERE id=?", (json.dumps(result), op["id"]))
                self.db.execute("UPDATE handoffs SET state='completed' WHERE id=?", (hid,))
                self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("recovery_result:"+hid, json.dumps(response)))
                self.event("resume_permitted", device=d["id"], lease=l["id"], operation=op["id"], payload=result)
            return response
        except (ObservationError, OSError, ValueError, Fault) as exc:
            self.fail_operation(op["id"], l["id"], d["id"], str(exc) if isinstance(exc, (ObservationError, Fault)) else type(exc).__name__)
            return {"state": "quarantined", "resume_permitted": False}

    def _return_current(self, l, h, op):
        current = self.db.execute("SELECT * FROM leases WHERE id=?", (l["id"],)).fetchone()
        device = self.device(l["device"])
        if not current or current["state"] != "returning" or device["state"] != "returning" or device["fence"] != op["fence"] or h["epoch"] != self.epoch:
            raise ObservationError("return ownership changed")
        return device

    def _finish_return(self, l, h, op):
        d = self.device(l["device"])
        # Unknown old subprocesses need explicit operator observation; borrower stop alone is insufficient.
        blocking = self.db.execute("SELECT id,kind,state,epoch,fence,created FROM operations WHERE device=? AND state IN ('unknown','running','prepared') AND id!=? ORDER BY created", (d["id"], op["id"])).fetchall()
        if blocking:
            with self.tx():
                self.db.execute("UPDATE operations SET state='waiting' WHERE id=?", (op["id"],))
                self.db.execute("UPDATE handoffs SET state='acknowledged' WHERE id=?", (h["id"],))
            return {"state": "quarantined", "reason": "old_coordinator_operations_need_attestation",
                    "blocking_operations": [dict(b) for b in blocking],
                    "remedy": "verify each old coordinator subprocess ended, then 'operation end OPERATION_ID --reason ...' or 'reconcile --device DEVICE --old-operations-ended'"}
        try:
            self._return_current(l, h, op)
            stopping = json.loads(op["result"] or "{}").get("stop_requested") is True
            inventory = self.reconcile()
            d = self._return_current(l, h, op)
            if not inventory["complete"]:
                if stopping:
                    self.db.execute("UPDATE operations SET state='waiting' WHERE id=?", (op["id"],))
                    return {"state": "returning", "reason": "stop_confirmation_pending",
                            "operation_id": op["id"], "occupancy_retained": True}
                raise ObservationError("inventory unknown")
            force_stop = d["kind"] == "emulator" and h["source"] == "borrower_process_exited"
            if stopping or (force_stop and d["observation"].get("online")):
                if not stopping:
                    self.external(self.adapter.stop, d, d["observation"])
                    self._return_current(l, h, op)
                    with self.tx():
                        self.db.execute("UPDATE operations SET result=? WHERE id=?",
                                        ('{"stop_requested":true}', op["id"]))
                        self.event("emulator_stop_requested", device=d["id"], lease=l["id"], operation=op["id"])
                inventory = self.reconcile()
                d = self._return_current(l, h, op)
                if not inventory["complete"] or d["observation"].get("online") or d["observation"].get("booting"):
                    with self.tx():
                        self.db.execute("UPDATE operations SET state='waiting' WHERE id=?", (op["id"],))
                    return {"state": "returning", "reason": "stop_confirmation_pending",
                            "operation_id": op["id"], "occupancy_retained": True}
            elif d["observation"].get("online"):
                if not self.external(self.adapter.healthy, d, d["observation"]):
                    raise ObservationError("handoff health unknown")
            elif d["observation"].get("booting"):
                raise ObservationError("emulator offline state unproven")
            elif d["kind"] == "physical":
                raise ObservationError("physical offline")
            self._return_current(l, h, op)
            expires_at = None
            with self.tx():
                self.db.execute("UPDATE leases SET state='closed',closed_at=? WHERE id=?", (self.wall(), l["id"]))
                self.db.execute("UPDATE requests SET state='closed' WHERE id=?", (l["request"],))
                self.db.execute("UPDATE devices SET state='available',fence=fence+1 WHERE id=?", (d["id"],))
                if not d["observation"].get("online"):
                    self.db.execute("DELETE FROM claims WHERE device=?", (d["id"],))
                    self.db.execute("DELETE FROM emulator_retention WHERE device=?", (d["id"],))
                elif d["kind"] == "emulator":
                    expires_at = self.wall() + EMULATOR_RETENTION_SECONDS
                    self.db.execute("INSERT OR REPLACE INTO emulator_retention(device,expires_at) VALUES(?,?)",
                                    (d["id"], expires_at))
                self.db.execute("UPDATE operations SET state='completed',result=? WHERE id=?", ('{"baseline":"retained; borrower changes unobserved"}', op["id"]))
                self.db.execute("UPDATE handoffs SET state='completed' WHERE id=?", (h["id"],))
                self.event("lease_closed", device=d["id"], lease=l["id"], operation=op["id"], payload={
                    "baseline": "retained; borrower changes unobserved",
                    "emulator_retained_until": expires_at if d["kind"] == "emulator" and d["observation"].get("online") else None})
            return self.lease(l["id"])
        except (ObservationError, OSError, ValueError) as exc:
            self.fail_operation(op["id"], l["id"], d["id"], str(exc) if isinstance(exc, (ObservationError, Fault)) else type(exc).__name__)
            return {"state": "quarantined", "reason": "return_unknown"}

    def operation_end(self, operation, reason, stopped=False):
        """Explicitly close one dead operation as operator_verified_ended; never replays it.

        Attestable predicate:
        - terminal states are refused (already resolved), except a repeated
          'operator_verified_ended' which is idempotent;
        - 'unknown' is always attestable (outcome unprovable);
        - 'prepared'/'waiting' are attestable only when fenced below the
          device's current fence or from an older epoch (dead leftovers no live
          coordinator path can still own); at the current fence they require
          the old-client-stopped attestation;
        - 'running' always requires the old-client-stopped attestation.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise Fault("operation_end_reason_required")
        row = self.db.execute("SELECT * FROM operations WHERE id=?", (operation,)).fetchone()
        if not row:
            raise Fault("operation_not_found")
        if row["state"] == "operator_verified_ended":
            return self.unpack(row)
        if row["state"] in ("completed", "cancelled", "failed"):
            raise Fault("operation_already_terminal", 5,
                        details={"operation_id": row["id"], "state": row["state"]})
        device = self.db.execute("SELECT fence FROM devices WHERE id=?", (row["device"],)).fetchone()
        stale = device is None or row["fence"] < device["fence"] or row["epoch"] != self.epoch
        if row["state"] == "running" and stopped is not True:
            raise Fault("running_operation_requires_old_client_stopped", 5,
                        details={"operation_id": row["id"], "state": row["state"]})
        if row["state"] in ("prepared", "waiting") and not stale and stopped is not True:
            raise Fault("current_fence_operation_requires_old_client_stopped", 5,
                        details={"operation_id": row["id"], "state": row["state"], "fence": row["fence"]})
        with self.tx():
            result = {"operator_attested_ended": True, "reason": reason,
                      "previous_state": row["state"], "old_client_stopped": bool(stopped)}
            self.db.execute("UPDATE operations SET state='operator_verified_ended',result=? WHERE id=?",
                            (json.dumps(result), operation))
            # A handoff whose operation ended can never be acknowledged again.
            self.db.execute("UPDATE handoffs SET state='completed' WHERE operation=? AND state!='completed'", (operation,))
            self.event("operator_operation_ended", device=row["device"], lease=row["lease"], operation=operation,
                       payload={**result, "actor": {"uid": os.getuid(), "role": "operator"}})
        return self.unpack(self.db.execute("SELECT * FROM operations WHERE id=?", (operation,)).fetchone())

    def _stale_unknown_operations_safe_to_ignore(self, device, baseline_observation):
        """Return stale unknown operation IDs after two safe offline observations.

        This exception applies only to an emulator with a trusted, stable AVD
        identity, no open lease or uncertain occupancy, and no matching AVD in
        the trusted process inventory. The first observation was just applied
        by operator_reconcile; take a second one here to require consecutive
        evidence before ignoring an old unknown operation.
        """
        if device["kind"] != "emulator":
            return set()
        identity = baseline_observation.get("identity")
        if not identity or identity != device["spec"].get("avd_identity"):
            return set()
        stale = self.db.execute("""SELECT id,created FROM operations WHERE device=? AND state='unknown'
            AND created<? ORDER BY created""", (device["id"], self.wall()-STALE_UNKNOWN_OPERATION_SECONDS)).fetchall()
        if not stale:
            return set()
        stale_ids = {row["id"] for row in stale}

        def safe_observation():
            current = self.device(device["id"])
            observation = current["observation"]
            if (not self.complete or not self.capacity_trusted or
                    self._isolated_devices.get(device["id"]) is not None or
                    observation.get("online") is not False or
                    observation.get("booting") is True or
                    observation.get("identity") != identity):
                return False
            avd_name = current["spec"].get("avd_name")
            if any(instance.get("device_id") == device["id"] or
                   instance.get("avd") == avd_name
                   for instance in self._last_instances):
                return False
            if self.db.execute("SELECT 1 FROM leases WHERE device=? AND state!='closed'", (device["id"],)).fetchone():
                return False
            if self.db.execute("SELECT 1 FROM claims WHERE device=? AND state!='live'", (device["id"],)).fetchone():
                return False
            return True

        # The caller has just applied the first fresh observation.
        if not safe_observation():
            return set()
        second = self.reconcile()
        if not second.get("capacity_trusted", second.get("complete") is True) or not safe_observation():
            return set()
        # Re-read after observing so concurrent ledger changes cannot turn a
        # formerly eligible operation into an ignored active operation.
        cutoff = self.wall()-STALE_UNKNOWN_OPERATION_SECONDS
        current = self.db.execute("""SELECT id,created FROM operations WHERE device=? AND state='unknown'
            AND created<? ORDER BY created""", (device["id"], cutoff)).fetchall()
        return stale_ids & {row["id"] for row in current}

    def operator_reconcile(self, device, reason, stopped=False, operations_ended=False):
        if not reason:
            raise Fault("reconciliation_reason_required")
        if self.device(device)["state"] == "retired":
            raise Fault("retired_registration_requires_new_device_id", 5)
        if self.db.execute("SELECT 1 FROM operations WHERE device=? AND (state='running' OR (kind='auto-reclaim' AND state='waiting'))", (device,)).fetchone():
            raise Fault("device_operation_in_progress", 5)
        baseline_observation = dict(self.device(device)["observation"])
        result = self.reconcile()
        if not self.complete:
            return result
        # Attestation explicitly covers old coordinator subprocesses, never inferred from PID.
        if operations_ended:
            # Sweep predicate: an operation is attestable when it is 'unknown'
            # (outcome unprovable, e.g. after restart) or a dead 'prepared'/
            # 'waiting' leftover fenced below the device's current fence (no
            # live coordinator path can still own it). 'running' operations and
            # anything at the current fence keep blocking; the earlier
            # device_operation_in_progress refusal and per-operation
            # 'operation end' handle those with stronger evidence.
            fence = self.device(device)["fence"]
            with self.tx():
                swept = self.db.execute("""UPDATE operations SET state='operator_verified_ended' WHERE device=?
                    AND (state='unknown' OR (state IN ('prepared','waiting') AND fence<?))""", (device, fence)).rowcount
                self.event("operator_operations_ended", device=device, payload={"reason": reason, "source": "operator attestation", "operations_ended": swept})
        l = self.db.execute("SELECT * FROM leases WHERE device=? AND state!='closed'", (device,)).fetchone()
        if l and stopped:
            # Reuse return protocol with new epoch/fence, old handoffs stay historical.
            with self.tx():
                self.db.execute("UPDATE handoffs SET state='completed' WHERE lease=?", (l["id"],))
                self.db.execute("UPDATE leases SET state='returning' WHERE id=?", (l["id"],))
                self.db.execute("UPDATE devices SET state='returning' WHERE id=?", (device,))
                d = self.device(device)
                opid = self._operation(d, l, "return")
                hid = ident()
                self.db.execute("INSERT INTO handoffs VALUES(?,?,?,?,?,'acknowledged','stopped','operator attestation',?)", (hid, l["id"], opid, d["fence"], self.epoch, self.wall()))
                self.event("operator_stopped_attestation", device=device, lease=l["id"], payload={"reason": reason})
            h = self.db.execute("SELECT * FROM handoffs WHERE id=?", (hid,)).fetchone()
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (opid,)).fetchone()
            return self._finish_return(l, h, op)
        if not l:
            stale_unknowns = self._stale_unknown_operations_safe_to_ignore(
                self.device(device), baseline_observation)
            pending = [row for row in self.db.execute("""SELECT id,state FROM operations WHERE device=?
                AND state IN ('prepared','running','waiting','unknown')""", (device,)).fetchall()
                if row["id"] not in stale_unknowns]
            if not pending and (self.device(device)["state"] != "quarantined" or stopped):
                d = self.device(device)
                with self.tx():
                    self.db.execute("UPDATE devices SET state=? WHERE id=?", ("available" if d["kind"] == "emulator" or d["observation"].get("online") else "offline", device))
                    if stopped:
                        self.db.execute("UPDATE claims SET state='live' WHERE device=? AND state='foreign'", (device,))
                    self.event("operator_reconciled", device=device, payload={"reason": reason, "old_client_stopped": stopped})
        return {"state": self.device(device)["state"], "occupancy_retained": bool(l)}

    def history(self, after=0, device=None, lease=None, task=None):
        sql, args = "SELECT * FROM events WHERE seq>?", [int(after)]
        if device:
            sql += " AND device=?"; args.append(device)
        if lease:
            sql += " AND lease=?"; args.append(lease)
        if task:
            sql += " AND (request IN (SELECT id FROM requests WHERE json_extract(body,'$.task')=?) OR lease IN (SELECT l.id FROM leases l JOIN requests r ON l.request=r.id WHERE json_extract(r.body,'$.task')=?))"; args.extend([task, task])
        result = [self.unpack(r) for r in self.db.execute(sql+" ORDER BY seq LIMIT 1000", args)]
        for event in result:
            event["policy_version"] = POLICY
            event["actor_uid"] = os.getuid()
            event["at_utc"] = datetime.fromtimestamp(event["at"], timezone.utc).isoformat()
        return result

    def backup(self, destination):
        target = Path(destination)
        if target.exists():
            raise Fault("backup_destination_exists")
        secure_write(target, "")
        out = sqlite3.connect(target)
        try:
            self.db.backup(out)
        finally:
            out.close()
        with self.tx():
            self.event("backup_created", payload={"consistent": True})
        return {"state": "backed_up", "path": str(target), "contains": "credential hashes, private task metadata"}

    def retention(self):
        cutoff = self.wall()-180*86400
        # Preserve all live chains; delete closed chains only as complete units.
        with self.tx():
            ids = [r[0] for r in self.db.execute("SELECT id FROM leases WHERE state='closed' AND closed_at<?", (cutoff,))]
            for lid in ids:
                r = self.db.execute("SELECT request FROM leases WHERE id=?", (lid,)).fetchone()[0]
                self.db.execute("DELETE FROM events WHERE lease=? OR request=?", (lid,r))
                self.db.execute("DELETE FROM meta WHERE key IN (SELECT 'recovery_result:'||id FROM handoffs WHERE lease=?)", (lid,))
                self.db.execute("DELETE FROM handoffs WHERE lease=?", (lid,))
                self.db.execute("DELETE FROM operations WHERE lease=?", (lid,))
                self.db.execute("DELETE FROM leases WHERE id=?", (lid,))
                self.db.execute("DELETE FROM meta WHERE key=?", ("lease_device:"+lid,))
                self.db.execute("DELETE FROM requests WHERE id=?", (r,))
                self.db.execute("DELETE FROM meta WHERE key IN (?,?)", ("request_auth:"+r, "request_owner:"+r))
            unlinked = self.db.execute("DELETE FROM events WHERE at<? AND lease IS NULL AND request IS NULL AND operation IS NULL", (cutoff,)).rowcount
            self.db.execute("DELETE FROM bindings WHERE at<? AND device NOT IN (SELECT device FROM leases WHERE state!='closed')", (cutoff,))
            for request in self.db.execute("SELECT id FROM requests WHERE state IN ('cancelled','timed_out') AND created<? AND id NOT IN (SELECT request FROM leases)", (cutoff,)).fetchall():
                self.db.execute("DELETE FROM events WHERE request=?", (request[0],))
                self.db.execute("DELETE FROM meta WHERE key IN (?,?)", ("request_auth:"+request[0], "request_owner:"+request[0]))
                self.db.execute("DELETE FROM requests WHERE id=?", (request[0],))
            self.event("retention_applied", payload={"unlinked_events": unlinked, "closed_chains": len(ids), "metadata_days": 180, "attachments_days": 7})
        attachments = self.root/"attachments"
        removed = 0
        if attachments.exists():
            for p in attachments.iterdir():
                if p.is_file() and not p.is_symlink() and p.stat().st_mtime < self.wall()-7*86400:
                    p.unlink(); removed += 1
        return {"closed_chains": len(ids), "attachments_removed": removed}


def _synchronized(method):
    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.locked():
            return method(self, *args, **kwargs)
    return wrapped

# One in-process state owner; external actions release this mutex. SQLite's
# BEGIN IMMEDIATE also protects durability; never share the ledger with a second daemon.
# next_maintenance_job is deliberately excluded: workers wait on the job
# condition there and must not hold the state mutex while idle.
for _name in ("register", "retire", "delete", "reconcile", "borrow", "request", "device", "devices", "tick",
              "control_tick", "run_maintenance_job", "maintenance_status", "maintenance_failed",
              "renew", "lease", "cancel", "return_lease", "recover", "acknowledge", "find_request",
              "operation_end", "operator_reconcile", "history", "backup", "retention", "auth_lease", "auth_request"):
    setattr(Library, _name, _synchronized(getattr(Library, _name)))
