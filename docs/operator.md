# Operator guide

Service deployment, device registration, quarantine recovery and ledger administration.
All of this requires the operator credential file at `~/.device-library-runtime/operator.credential`.
Borrowers should read `docs/borrowing.md` instead.

## Runtime layout and trust boundary

The production socket and lock always live at `~/.device-library-runtime/`, independently of cwd, FM_HOME, XDG variables and `--data-dir`.
The selected data directory is pinned there; a different directory is refused rather than opening another pool.
Default data is `~/.local/share/device-library/`; use local storage, never network/cloud-synchronized storage.
Directories are private, and credentials, socket and DB are mode 0600.
The same OS user can access these files, so this provides cooperative arbitration rather than malicious-client isolation.
Read-only device/history APIs are visible to the OS user; mutation requires borrower or operator credentials.

## Running the service

```sh
device-library serve --init   # first run only: creates the first ledger
device-library serve          # later starts omit --init; supervised foreground terminal/service
```

Production `serve` explicitly opts into discovery and device commands; it is not a harmless demo command.
A missing ledger/manifest or unsupported schema fails closed; deleting a DB never proves devices are free.
Every service start creates a new epoch, revokes outstanding leases, cancels unallocated queued requests and quarantines outstanding devices.
It never replays old Android actions. Same-lease continuation after restart is not implemented: stop and return/reconcile, then borrow again.
A pending old return can receive a new handoff, but unknown old coordinator operations still need operator verification.
A database write failure fail-stops the daemon, preventing further coordinator work without durable audit.

## Registering devices

Physical device, via a JSON spec file:

```json
{
  "hardware_serial": "VERIFIED_HARDWARE_SERIAL",
  "serials": ["VERIFIED_USB_SERIAL", "VERIFIED_WIFI_SERIAL"],
  "model": "Pixel 7",
  "lock_policy": "no-credential-wake",
  "capabilities": {"api": "35"}
}
```

Both connection aliases belong to one generated stable device ID.
Discovery checks `ro.serialno` and `ro.product.model`; model names never merge identities.

For an emulator, register an existing AVD (this tool never creates one).
The launch name is the `.ini` descriptor basename in the AVD root, and its `path=` must resolve to the registered storage directory.
The directory basename may differ from the launch name; registration, start and ongoing observation reject a missing or mismatched descriptor.

```json
{
  "avd_name": "Pixel_API35",
  "avd_path": "/absolute/avd-root/Pixel_API35.avd",
  "avd_identity": "v2:VOLUME_UUID:INODE:CONFIG_SHA256",
  "sdk_root": "/absolute/android-sdk",
  "capabilities": {"api": "35"}
}
```

Resolve the absolute storage path and compute its identity without accessing a device, then register:

```sh
python3 -c 'import json; from pathlib import Path; from device_library.adapter import avd_identity; p=Path("/absolute/avd-root/Pixel_API35.avd").resolve(strict=True); print(json.dumps({"avd_path":str(p),"avd_identity":avd_identity(p)}))'
device-library --credential-file ~/.device-library-runtime/operator.credential \
  devices register --kind emulator --alias Pixel_API35 --spec-file avd.json
# Physical registration uses --kind physical and its corresponding spec.
```

On macOS, `avd_identity()` returns `v2:VOLUME_UUID:INODE:CONFIG_SHA256`. The adapter reads the UUID for the filesystem containing the AVD directory with `getattrlist(ATTR_VOL_UUID)`; the filesystem device number is not part of this cross-restart identity. A v2 registration stores the resolved absolute AVD path and requires its launch descriptor to point to that same directory. Other platforms continue to use `DEVICE:INODE:CONFIG_SHA256`.

Existing three-part registrations remain unchanged and are compared strictly, including their filesystem device number. The coordinator does not migrate them automatically; a changed or unverifiable identity isolates that device and requires the existing operator process. Do not replace a legacy identity with a current v2 value unless the old registration is separately retired and the AVD has been verified safe to re-register.

Duplicate AVD names across SDK/AVD roots are unsupported and block discovery.
Starts use `android emulator start <avd>` with explicit ANDROID_AVD_HOME only.
and block until Android CLI reports the emulator fully ready (900-second command timeout).
Shutdown uses only `android emulator stop <serial>` and waits for Android CLI to finish.
Device-library does not monitor startup logs, retry llvmpipe boots, or save snapshots itself;
GPU and snapshot behavior follow Android CLI and the AVD configuration. Existing registration `gpu` metadata
is retained for compatibility but is not passed to the CLI.
Inventory must match adb transports with host emulator processes.
A registered running AVD additionally needs executable SDK path and inherited AVD-root evidence from `ps eww`.
Unknown process/layout formats block starts rather than assuming spare capacity.
Foreign instances count against capacity and are never stopped automatically.
An already-running registration, or externally started registered AVD, remains quarantined until explicit operator transfer.

## Retiring and deleting registrations

For obsolete registration metadata only:

```sh
device-library --credential-file ~/.device-library-runtime/operator.credential \
  devices retire DEVICE_ID --reason 'Verified storage recreated and old user stopped' \
  --old-client-stopped
```

On macOS, v2 storage identity binds the volume UUID, directory inode and config.ini digest; validation also requires the canonical registered path and launch descriptor to match. Other platforms and existing registrations use the strict `DEVICE:INODE:CONFIG_SHA256` identity. A replaced volume, directory, configuration, or descriptor path, and any unreadable v2 UUID, fails that device's observation: the registration is quarantined in isolation (healthy devices stay schedulable) and requires operator investigation; automatic identity migration is unsupported.
After verifying old direct actions stopped, retire the obsolete registration, then register the new identity under a fresh device ID.
Retirement refuses any unclosed lease or unresolved coordinator operation and preserves all historical leases/bindings.
It never stops/deletes an AVD or frees a running instance slot; that instance remains foreign until transferred.
Retired registrations are excluded from identity checks and scheduling, including after restore.

A retired registration can be permanently removed from the ledger:

```sh
device-library --credential-file ~/.device-library-runtime/operator.credential \
  devices delete DEVICE_ID
```

Deletion refuses every non-`retired` state, any unclosed lease, any linked claim, unresolved request targeting the device,
unresolved operation (including unknown outcomes), or unfinished handoff.
Operations in `completed`, `cancelled`, or `operator_verified_ended` allow deletion; all other states, including `failed`, block it.
It also refuses positive online/running evidence from the ledger's observations, including a replacement registration sharing the
identity/storage and observed foreign emulator instances. It never refreshes discovery, calls adb, inspects AVD storage, stops a
device or deletes device files, and it does not certify that a device is offline. There is no force flag.
Success returns `result: {"state":"deleted","id":"DEVICE_ID"}`; policy refusals exit 5, missing operator credentials exit 4, and
an unknown or already deleted ID returns `device_not_found` with exit 2. The `device_deleted` audit event retains the full
registration snapshot and is available through `history --device`, `audit export` and `watch`. Closed leases, requests,
operations, handoffs and bindings retain their history; closed lease device IDs are archived in ledger metadata so `lease show`
and `request show` keep reporting the original device ID.

## Reconcile: releasing quarantine

For cases that still require operator confirmation, first verify all old direct actions and coordinator subprocesses have ended, then explicitly attest:

```sh
device-library --credential-file ~/.device-library-runtime/operator.credential reconcile \
  --device DEVICE_ID --reason 'Verified old users and owned operations stopped' \
  --old-client-stopped --old-operations-ended
```

A reason alone observes; it does not transfer or release quarantine.
An operation currently running in this coordinator cannot be attested away.
A trusted observation can automatically release a quarantined emulator only when it confirms the emulator is offline and no process for it remains, and every blocking `unknown` operation has remained unknown for more than 24 hours. Booting or online emulators, live processes, changed identity, unknown/foreign occupancy and physical devices still require operator confirmation. This age exception applies only to `unknown`; `prepared`, `running` and `waiting` operations continue to block automatic release. Other `unknown` operations require the separate `--old-operations-ended` attestation.
These flags neither kill processes nor establish evidence automatically; the operator must possess that evidence.
There is no global adb-server kill, fuzzy PID kill or destructive reset path.

When a failed return is retried after fencing, dead `prepared`/`waiting` operations from the old fence can remain.
A blocked return or reconcile reports `old_coordinator_operations_need_attestation` with a `blocking_operations` list naming each
operation ID, kind, state, epoch and fence, plus the remedy commands. `--old-operations-ended` sweeps every `unknown` operation
and every `prepared`/`waiting` operation fenced below the device's current fence; operations at the current fence and `running`
operations keep blocking.

To close one operation explicitly:

```sh
device-library --credential-file ~/.device-library-runtime/operator.credential \
  operation end OPERATION_ID --reason 'Borrower process exited; verified no coordinator subprocess remains'
```

A reason is mandatory and the event records the operator UID, previous state and attestation.
`unknown` and old-fence `prepared`/`waiting` operations are attestable directly; current-fence `prepared`/`waiting` and any
`running` operation additionally require `--old-client-stopped`, and `running` is refused without it.
Terminal operations (`completed`, `cancelled`, `failed`) are refused; repeating `end` on an already `operator_verified_ended`
operation is idempotent.

## Inspection

```sh
device-library doctor
device-library devices list
device-library operation show OPERATION_ID
device-library history --device DEVICE_ID        # also --lease / --task
device-library watch --after 123 --follow
device-library audit export --after 123
```

Replies are JSON with schema_version, ok and library_id/epoch when available.
History/audit/watch return at most 1000 ordered events; paginate with the last seq as `--after`.
Audit export is a JSON envelope, not raw JSONL. Unchanged inventory observations are coalesced.
`lease show`, `request show` and `devices list` expose an `attention` record with the borrower, session, task and pending action;
`history` and `watch --follow` deliver the durable `lease_expiry_notice`.
Doctor reports freshness/support without silently repairing devices, including the two-level observation trust:
`emulator_capacity_trusted` (global adb/process agreement; unknown capacity blocks emulator starts) and
`isolated_devices` (per-device observation failures quarantined one device at a time).
Doctor also reports `maintenance` health: control/executor loop liveness with last success time, duration and
error, in-flight and oldest pending operations, per-device observation age, and the configured `emulator_capacity`.
A `failed` maintenance loop refuses new borrows; restart the coordinator and reconcile quarantined devices.

## Backup, restore, retention

Backup uses SQLite's consistent backup API, mode 0600, and refuses overwrite:

```sh
device-library --credential-file ~/.device-library-runtime/operator.credential backup /private/path/library.sqlite3
```

Restore runs offline under the singleton lock and requires the operator credential:

```sh
device-library --credential-file ~/.device-library-runtime/operator.credential shutdown
device-library --credential-file ~/.device-library-runtime/operator.credential restore \
  /private/path/library.sqlite3 --data-dir ~/.local/share/device-library
device-library serve
```

Restore validates schema, integrity and library ID and preserves the old DB bytes, including corrupt targets and old journal/WAL sidecars.
An interrupted restore marker blocks serving until offline restore finishes.
Every restored device is quarantined, even when no loan exists in the snapshot; stale queued requests are cancelled and the next
serve creates a new epoch. Absence of a newer loan from an older snapshot does not prove its user stopped, so operator attestation
remains mandatory. Only schema 1 is supported; automatic migration is not implemented.

```sh
device-library --credential-file ~/.device-library-runtime/operator.credential retention
```

Metadata retention is 180 days and attachment retention is seven days.
Explicit `retention` removes complete closed-lease chains using UTC closure time, expired unallocated requests, old unlinked
events and old binding history. Live/unknown ownership is retained and a deletion marker records the policy action.
Backups and pre-restore snapshots are not automatically deleted. Schedule retention operationally; it is explicit in this release.
This is application-level auditing, not tamper-proof evidence against the same OS user.

## Exit codes

0 success · 2 invalid input/protocol/conflict · 3 queued/preparing/return pending/wait elapsed · 4 unauthorized or expired/fenced ·
5 quarantine/policy failure · 6 service/persistence/singleton failure · 7 disconnected result unknown.
A transport failure may have committed a request: retry the same key and credential.

## Adding a running emulator on another Mac

The setup window supports optional remote enrollment. Click **Done** to skip it during first launch. Later choose **Add devices → Add remote Mac** from the menu bar. On the other Mac, start the AVD and enable Remote Login for its owner. Enter the SSH account and address or an existing SSH alias. If macOS asks whether Device Library may find devices on the local network, choose **Allow** to reach a Mac on your LAN. For a new host, compare the displayed SHA-256 fingerprint with the one shown by **SSH setup** on the remote Mac, then choose **Trust and connect**. Select a running AVD and click **Add**. Registered Macs can be selected again using their existing pinned identity.

If SSH login has not been configured, open **SSH setup** on both Macs. On the borrowing Mac choose **Copy my public key**. On the emulator Mac, open Sharing settings, enable Remote Login for your account, paste the public key, review it and authorize SSH login to that account. The remote Mac only needs the app for this graphical pairing step when SSH is not already configured. A changed host key requires separate verification; the coordinator checks the pin on subsequent connections.

The earlier v0.1.17-preview.1 download supports remote registration by CLI. For that release or scripted registration:

1. On the remote Mac, enable Remote Login for the emulator's account and start the desired AVD. The local coordinator must be able to authenticate to that account noninteractively using OpenSSH. Its SSH target can be a host alias from the user's SSH config, including an alias configured for a custom port.
2. Obtain the remote SSH **host public key** from the remote Mac through a trusted channel. For an Ed25519 host key, the public key is in `/etc/ssh/ssh_host_ed25519_key.pub`. On that Mac, `ssh-keygen -E sha256 -lf /etc/ssh/ssh_host_ed25519_key.pub` shows its SHA256 fingerprint. The coordinator checks that the key and fingerprint match and pins the key for subsequent connections.
3. Obtain the remote emulator's exact launch name and storage identity. One way is to run the release CLI's `discover` on the remote Mac under the AVD owner's account and read the matching item's `spec.avd_name` and `spec.avd_identity`. The peer must be able to resolve that descriptor in the remote SSH environment. The local app bundles the peer and transfers it when needed.
4. On the Mac running the coordinator, fill in a registration file such as `remote.json`:

```json
{
  "ssh_target": "labuser@lab-mac.local",
  "host_key": "ssh-ed25519 <remote-host-public-key-base64>",
  "host_identity": "SHA256:<verified-host-fingerprint>",
  "avd_name": "Pixel_API35",
  "avd_identity": "<exact-storage-identity-from-the-remote-Mac>",
  "capabilities": {"api": "35"}
}
```

```sh
~/.local/bin/device-library \
  --credential-file "$HOME/.device-library-runtime/operator.credential" \
  devices register --kind remote-emulator --alias Lab-Pixel --spec-file remote.json
```

Registration probes the remote process and AVD identity before saving. The response contains the generated device ID. Agents borrow with their own borrower credential and the usual attribution arguments, specifying `--kind remote-emulator --device DEVICE_ID`. They use the granted selector and its `command_env` for the lifetime of the lease. Return closes the dedicated ADB connection and leaves the remote emulator running.
