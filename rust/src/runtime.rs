use serde_json::{json, Value};
use std::{
    fs::{self, OpenOptions},
    io::{BufRead, BufReader, Read, Write},
    os::unix::{
        fs::{MetadataExt, OpenOptionsExt},
        net::UnixStream,
    },
    path::{Path, PathBuf},
    time::Duration,
};
pub type Result<T> = std::result::Result<T, Fault>;
#[derive(Debug)]
pub struct Fault(pub Value);
pub fn fault(reason: &str, code: i32) -> Fault {
    Fault(json!({"schema_version":1,"ok":false,"reason":reason,"exit_code":code}))
}
impl From<std::io::Error> for Fault {
    fn from(_: std::io::Error) -> Self {
        fault("invalid_input_or_io_failure", 2)
    }
}
impl From<serde_json::Error> for Fault {
    fn from(_: serde_json::Error) -> Self {
        fault("invalid_input_or_io_failure", 2)
    }
}
impl From<rusqlite::Error> for Fault {
    fn from(_: rusqlite::Error) -> Self {
        fault("ledger_unwritable_or_corrupt", 6)
    }
}
pub fn home() -> Result<PathBuf> {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .ok_or_else(|| fault("home_unavailable", 6))
}
pub fn private_file(path: &Path, data: &[u8]) -> Result<()> {
    let mut f = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(path)?;
    f.write_all(data)?;
    f.sync_all()?;
    Ok(())
}
pub fn credential(path: &Path) -> Result<String> {
    let mut f = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .map_err(|_| fault("unsafe_private_path", 6))?;
    let m = f.metadata()?;
    if !m.is_file() || m.uid() != unsafe { libc::getuid() } || m.mode() & 0o077 != 0 {
        return Err(fault("unsafe_private_path", 6));
    }
    let mut buf = String::new();
    f.read_to_string(&mut buf)?;
    let token = buf.trim();
    if token.chars().count() < 32 {
        return Err(fault("invalid_credential_file", 4));
    }
    Ok(token.into())
}
pub fn random_id(count: usize) -> Result<String> {
    let mut bytes = vec![0; count];
    fs::File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    Ok(bytes.iter().map(|x| format!("{x:02x}")).collect())
}
pub fn call(runtime: &Path, command: &str, args: &Value, token: &str) -> Result<Value> {
    let error = |stage: &str| {
        let connect = stage == "connect";
        let mut f = if connect {
            fault("coordinator_unavailable", 6)
        } else {
            fault("coordinator_disconnected_result_unknown", 7)
        };
        f.0["details"] = json!({"stage":stage,"command":command,"request_sent":if connect {json!(false)}else{json!("possibly")}});
        if !connect {
            f.0["details"]["args"] = args.clone();
        }
        f.0["details"]["remedy"]=json!(match (connect,command) {
            (true,_)=>"Reconnect and retry; no request was sent.",
            (_, "borrow")=>"Retry the identical borrower/session/request-key and credential to retrieve the original request.",
            (_, "recover")=>"Retry recover with the same lease/kind to retrieve its pending handoff; if completed, query lease status before starting a new recovery.",
            (_, "acknowledge")=>"Retry the same handoff/state and credential; continue only after resume_permitted=true.",
            (_, "return")=>"Retry return for the same lease to retrieve its handoff or closed status.",
            (_, "renew")=>"Query lease status first; renewal may have committed. Renew again only if still needed.",
            _=>"Query the relevant request/lease/operation before retrying a mutation; its result may have committed."
        });
        f
    };
    let mut wire = serde_json::to_vec(&json!({"command":command,"args":args,"credential":token}))?;
    wire.push(b'\n');
    let mut s =
        UnixStream::connect(runtime.join("coordinator.sock")).map_err(|_| error("connect"))?;
    let timeout = Some(Duration::from_secs(300));
    s.set_read_timeout(timeout)?;
    s.set_write_timeout(timeout)?;
    s.write_all(&wire).map_err(|_| error("send"))?;
    let mut data = Vec::new();
    BufReader::new(s)
        .take(2 << 20)
        .read_until(b'\n', &mut data)
        .map_err(|_| error("read"))?;
    if data.last() != Some(&b'\n') {
        return Err(error("decode"));
    }
    let reply: Value = serde_json::from_slice(&data).map_err(|_| error("decode"))?;
    if !reply["ok"].is_boolean() {
        return Err(error("decode"));
    }
    Ok(reply)
}
pub fn lock_runtime(runtime: &Path) -> Result<fs::File> {
    use std::os::{fd::AsRawFd, unix::fs::DirBuilderExt};
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(runtime)?;
    let m = fs::symlink_metadata(runtime)?;
    if !m.is_dir() || m.uid() != unsafe { libc::getuid() } || m.mode() & 0o077 != 0 {
        return Err(fault("unsafe_private_path", 6));
    }
    let f = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .custom_flags(libc::O_NOFOLLOW)
        .mode(0o600)
        .open(runtime.join("coordinator.lock"))?;
    if unsafe { libc::flock(f.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        return Err(fault("coordinator_already_running", 6));
    }
    Ok(f)
}
pub fn same_token(a: &str, b: &str) -> bool {
    use subtle::ConstantTimeEq;
    !a.is_empty() && bool::from(a.as_bytes().ct_eq(b.as_bytes()))
}
