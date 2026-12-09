use clap::{Args, Parser, Subcommand};
use std::path::PathBuf;

#[derive(Parser)]
#[command(name = "device-library", about = "Cooperative Android device library")]
pub struct Cli {
    #[arg(long)]
    pub json: bool,
    #[arg(long)]
    pub credential_file: Option<PathBuf>,
    #[arg(long)]
    pub test_runtime: Option<PathBuf>,
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand)]
pub enum Command {
    /// Find locally attached Android phones and existing Android Virtual Devices.
    Discover,
    /// Read a single SSH endpoint's proposed host key for operator verification.
    RemoteHostKey { target: String },
    /// List verified running AVDs using a previously confirmed host public key.
    RemoteDiscover { target: String, host_key: String },
    #[command(
        about = "(operator) run the lending coordinator service in the foreground; --init creates the first ledger"
    )]
    Serve(ServeArgs),
    #[command(
        about = "borrow one Android device: queues or activates a 30-minute lease granting direct sim-use/adb access via an explicit selector"
    )]
    Borrow(BorrowArgs),
    #[command(
        about = "inspect (show) or cancel a borrow request you made, or find it again by borrower/session/request-key after losing its ID"
    )]
    Request(RequestArgs),
    #[command(
        about = "inspect your lease (show) or explicitly extend a still-active one (renew; two-hour continuous maximum)"
    )]
    Lease(LeaseArgs),
    #[command(
        about = "acknowledge a coordinator handoff after pausing or stopping all direct device actions"
    )]
    Handoff(HandoffArgs),
    #[command(about = "(operator) inspect (show) or attest an ended (end) coordinator operation")]
    Operation(OperationArgs),
    #[command(about = "(operator) cancel a queued borrow request by ID")]
    Cancel(CancelArgs),
    #[command(
        about = "return a borrowed device; --stopped attests all direct actions stopped and completes the return handoff"
    )]
    Return(ReturnArgs),
    #[command(
        about = "request a narrowly scoped recovery on your leased device, then acknowledge the resulting handoff"
    )]
    Recover(RecoverArgs),
    #[command(
        about = "list registered devices and their state; operator-only verbs register/retire/delete manage registrations"
    )]
    Devices(DevicesArgs),
    #[command(
        about = "(operator) read the event log, optionally filtered by --device/--lease/--task"
    )]
    History(HistoryArgs),
    #[command(about = "(operator) print ledger events; --follow keeps streaming new ones")]
    Watch(WatchArgs),
    #[command(about = "(operator) export audit events as a JSON envelope (audit export)")]
    Audit(AuditArgs),
    #[command(
        about = "(operator) release device quarantine after verifying old borrowers and coordinator operations ended"
    )]
    Reconcile(ReconcileArgs),
    #[command(
        about = "(operator) write a consistent SQLite backup of the ledger; refuses overwrite"
    )]
    Backup(BackupArgs),
    #[command(
        about = "(operator) offline-restore the ledger from a backup; requires the operator credential"
    )]
    Restore(RestoreArgs),
    #[command(about = "(operator) delete expired metadata per the 180-day/7-day retention policy")]
    Retention,
    #[command(
        about = "check service health, ledger freshness and support status without contacting or repairing devices"
    )]
    Doctor,
    /// Read the three-state menu bar health summary.
    MenuStatus,
    #[command(about = "(operator) stop the running coordinator service")]
    Shutdown,
}

#[derive(Args)]
pub struct ServeArgs {
    #[arg(
        long,
        help = "ledger data directory (default: ~/.local/share/device-library)"
    )]
    pub data_dir: Option<String>,
    #[arg(long, help = "explicitly create first ledger")]
    pub init: bool,
    #[arg(long, help = "requires --test-runtime; never invokes Android tools")]
    pub fake_fixture: Option<String>,
    #[arg(
        long,
        help = "validated host capacity: maximum simultaneous emulator instances counted by claims (1-64; persisted in the ledger; default 3 when unset)"
    )]
    pub emulator_capacity: Option<i64>,
}

#[derive(Args)]
pub struct BorrowArgs {
    #[arg(long, value_parser = ["physical", "emulator", "remote-emulator", "any"], help = "kind of device to borrow (a request borrows exactly one device; remote-emulator requires --device)")]
    pub kind: String,
    #[arg(
        long,
        help = "your borrower identity label (attribution, not authentication)"
    )]
    pub borrower: String,
    #[arg(
        long,
        help = "stable session ID; reuse it with the same key and credential file to retrieve your request"
    )]
    pub session: String,
    #[arg(
        long,
        help = "idempotency key: retry the identical request to retrieve it; use a fresh key for a new loan"
    )]
    pub request_key: String,
    #[arg(
        long,
        help = "human-readable sentence describing this borrow (required)"
    )]
    pub task: Option<String>,
    #[arg(
        long,
        help = "explicit stable task/session PID; exit ends loan (default: find a verifiable session parent)"
    )]
    pub owner_pid: Option<i64>,
    #[arg(long, help = "request a specific registered device ID")]
    pub device: Option<String>,
    #[arg(
        long,
        help = "capability constraint, repeatable, e.g. --requires api=35"
    )]
    pub requires: Vec<String>,
    #[arg(
        long,
        default_value = "0",
        help = "seconds to poll; timeout leaves request queued"
    )]
    pub wait: f64,
    #[arg(
        long,
        default_value = "3600",
        help = "seconds the request may stay queued before expiring (default: 3600)"
    )]
    pub queue_timeout: f64,
}

#[derive(Args)]
pub struct RequestArgs {
    #[arg(value_parser = ["show", "cancel", "find"], help = "action to perform on the record")]
    pub verb: String,
    #[arg(help = "ID of the request, lease, handoff or operation (not used with request find)")]
    pub id: Option<String>,
    #[arg(long, help = "find: your borrower identity label used at borrow time")]
    pub borrower: Option<String>,
    #[arg(long, help = "find: your session ID used at borrow time")]
    pub session: Option<String>,
    #[arg(long, help = "find: your idempotency request key used at borrow time")]
    pub request_key: Option<String>,
}

#[derive(Args)]
pub struct LeaseArgs {
    #[arg(value_parser = ["show", "renew"], help = "action to perform on the record")]
    pub verb: String,
    #[arg(help = "ID of the request, lease, handoff or operation (not used with request find)")]
    pub id: String,
}

#[derive(Args)]
pub struct HandoffArgs {
    #[arg(value_parser = ["acknowledge"], help = "action to perform on the record")]
    pub verb: String,
    #[arg(help = "ID of the request, lease, handoff or operation (not used with request find)")]
    pub id: String,
    #[arg(long, value_parser = ["paused", "stopped"], help = "paused: direct actions paused for recovery; stopped: all direct actions and streams stopped")]
    pub state: String,
}

#[derive(Args)]
pub struct OperationArgs {
    #[arg(value_parser = ["show", "end"], help = "action to perform on the record")]
    pub verb: String,
    #[arg(help = "ID of the request, lease, handoff or operation (not used with request find)")]
    pub id: String,
    #[arg(
        long,
        help = "required for 'end': why the operator verified this operation ended"
    )]
    pub reason: Option<String>,
    #[arg(
        long,
        help = "required for 'end' on running or current-fence operations"
    )]
    pub old_client_stopped: bool,
}

#[derive(Args)]
pub struct CancelArgs {
    #[arg(help = "request ID to cancel")]
    pub id: String,
}

#[derive(Args)]
pub struct ReturnArgs {
    #[arg(help = "lease ID to return")]
    pub id: String,
    #[arg(
        long,
        default_value = "borrower_return",
        help = "why the device is returned (default: borrower_return)"
    )]
    pub reason: String,
    #[arg(
        long,
        help = "attest all direct actions and streams stopped; acknowledge the return handoff"
    )]
    pub stopped: bool,
    #[arg(
        long,
        default_value = "0",
        help = "seconds to wait for closure after --stopped"
    )]
    pub wait: f64,
}

#[derive(Args)]
pub struct RecoverArgs {
    #[arg(help = "lease ID to recover")]
    pub id: String,
    #[arg(long, value_parser = ["wake", "close-system-anr"], help = "wake: dismiss keyguard (physical); close-system-anr: dismiss a system ANR dialog (emulator)")]
    pub kind: String,
}

#[derive(Args)]
pub struct DevicesArgs {
    #[arg(value_parser = ["list", "register", "retire", "delete"], help = "list is borrower-safe; register/retire/delete are operator-only")]
    pub verb: String,
    #[arg(help = "device ID (required for retire/delete)")]
    pub id: Option<String>,
    #[arg(long, help = "why; required for retire")]
    pub reason: Option<String>,
    #[arg(
        long,
        help = "operator attests all old direct actions stopped (retire)"
    )]
    pub old_client_stopped: bool,
    #[arg(long, value_parser = ["physical", "emulator", "remote-emulator"], help = "device kind (register)")]
    pub kind: Option<String>,
    #[arg(long, help = "human-readable registration alias (register)")]
    pub alias: Option<String>,
    #[arg(long, help = "JSON stable identity/policy; see docs/operator.md")]
    pub spec_file: Option<String>,
}

#[derive(Args)]
pub struct HistoryArgs {
    #[arg(
        long,
        default_value = "0",
        help = "paginate from this event sequence number"
    )]
    pub after: i64,
    #[arg(long, help = "filter by device ID")]
    pub device: Option<String>,
    #[arg(long, help = "filter by lease ID")]
    pub lease: Option<String>,
    #[arg(long, help = "filter by task label")]
    pub task: Option<String>,
}

#[derive(Args)]
pub struct WatchArgs {
    #[arg(
        long,
        default_value = "0",
        help = "paginate from this event sequence number"
    )]
    pub after: i64,
    #[arg(long, help = "filter by device ID")]
    pub device: Option<String>,
    #[arg(long, help = "filter by lease ID")]
    pub lease: Option<String>,
    #[arg(long, help = "filter by task label")]
    pub task: Option<String>,
    #[arg(long, help = "keep polling and print new events")]
    pub follow: bool,
}

#[derive(Args)]
pub struct AuditArgs {
    #[arg(value_parser = ["export"], help = "export (only verb)")]
    pub verb: String,
    #[arg(
        long,
        default_value = "0",
        help = "paginate from this event sequence number"
    )]
    pub after: i64,
    #[arg(long, help = "filter by device ID")]
    pub device: Option<String>,
    #[arg(long, help = "filter by lease ID")]
    pub lease: Option<String>,
    #[arg(long, help = "filter by task label")]
    pub task: Option<String>,
}

#[derive(Args)]
pub struct ReconcileArgs {
    #[arg(long, help = "device ID to reconcile")]
    pub device: String,
    #[arg(
        long,
        help = "why you attest; a reason alone only records an observation"
    )]
    pub reason: String,
    #[arg(long, help = "operator attests ALL old direct actions stopped")]
    pub old_client_stopped: bool,
    #[arg(long, help = "operator verified old coordinator subprocesses ended")]
    pub old_operations_ended: bool,
}

#[derive(Args)]
pub struct BackupArgs {
    #[arg(help = "destination file for the backup")]
    pub path: String,
}

#[derive(Args)]
pub struct RestoreArgs {
    #[arg(help = "backup file to restore from")]
    pub path: String,
    #[arg(long, help = "data directory to restore into")]
    pub data_dir: String,
}
