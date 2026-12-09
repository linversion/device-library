use crate::{
    args::ServeArgs,
    ledger::{event, rows, Ledger},
    runtime::*,
};
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    os::fd::AsRawFd,
    os::unix::{
        fs::{FileTypeExt, PermissionsExt},
        net::{UnixListener, UnixStream},
    },
    path::{Path, PathBuf},
    time::Duration,
};

pub struct Service {
    pub lib: Ledger,
    pub fixture: Option<PathBuf>,
    pub host: Option<crate::host::Host>,
    pub observation: Value,
    admin: String,
    pub stopping: bool,
}
pub fn field<'a>(a: &'a Value, key: &str) -> Result<&'a str> {
    a[key].as_str().ok_or_else(|| fault("invalid_arguments", 2))
}
fn read_request(s: &mut UnixStream) -> Result<Value> {
    let mut line = Vec::new();
    BufReader::new(s)
        .take(1048577)
        .read_until(b'\n', &mut line)?;
    if line.len() > 1048576 {
        return Err(fault("request_too_large", 2));
    }
    if line.last() != Some(&b'\n') {
        return Err(fault("incomplete_request", 2));
    }
    let req: Value = serde_json::from_slice(&line)?;
    if !req.is_object() {
        return Err(fault("request_must_be_object", 2));
    }
    Ok(req)
}
impl Service {
    pub fn snapshot(&self) -> Result<Value> {
        match &self.fixture {
            Some(p) => Ok(serde_json::from_slice(&fs::read(p)?)?),
            None => Ok(self.host.as_ref().unwrap().inventory.clone()),
        }
    }
    fn dispatch(&mut self, req: Value) -> Result<Value> {
        if self.stopping {
            return Err(fault("coordinator_stopping", 6));
        }
        let cmd = field(&req, "command")?;
        let empty = json!({});
        let a = req.get("args").unwrap_or(&empty);
        if !a.is_object() {
            return Err(fault("invalid_arguments", 2));
        }
        let token = req
            .get("credential")
            .map_or(Some(""), Value::as_str)
            .ok_or_else(|| fault("credential_must_be_string", 4))?;
        if matches!(
            cmd,
            "register"
                | "retire"
                | "delete"
                | "reconcile"
                | "operation_end"
                | "backup"
                | "retention"
                | "shutdown"
        ) && !same_token(token, &self.admin)
        {
            return Err(fault("operator_credential_required", 4));
        }
        let result = match cmd {
            "menu_status" => {
                let anomaly = crate::leases::has_menu_attention(&self.lib.db, &self.lib.epoch)?;
                let status = if anomaly {
                    "attention"
                } else if self.observation["complete"] == false {
                    "degraded"
                } else {
                    "normal"
                };
                json!({"status":status})
            }
            "doctor" => {
                json!({"state":"running","library_id":self.lib.id,"epoch":self.lib.epoch,"policy":"cooperative-v1","adapter":if self.host.is_some(){"AndroidAdapter"}else{"FakeAdapter"},"data_dir":self.lib.dir,"emulator_capacity":self.lib.capacity,"inventory_complete":self.observation["complete"],"emulator_capacity_trusted":self.observation["capacity_trusted"],"isolated_devices":self.observation.get("device_errors").cloned().unwrap_or_else(||json!({})),"observation_reason":self.observation["reason"],"claims":self.lib.db.query_row("SELECT count(*) FROM claims",[],|r|r.get::<_,i64>(0))?})
            }
            "lease" | "renew" | "return" | "recover" | "acknowledge" => {
                let f = self.snapshot()?;
                crate::leases::dispatch(&mut self.lib, cmd, a, token, Some(&f), self.host.as_mut())?
            }
            "retention" => self.lib.retention()?,
            "reconcile" if self.host.is_some() => crate::host::reconcile(self, a)?,
            "reconcile" if a["device"].is_null() => {
                crate::fixture::tick(&mut self.lib, self.fixture.as_deref().unwrap())?
            }
            "reconcile" => {
                crate::fixture::reconcile(&mut self.lib, self.fixture.as_deref().unwrap(), a)?
            }
            "operation_end" => crate::leases::end_operation(&mut self.lib, a)?,
            "backup" => {
                let dest = Path::new(field(a, "path")?);
                if dest.exists() {
                    return Err(fault("backup_destination_exists", 2));
                }
                crate::restore::snapshot(&self.lib.db, dest)?;
                event(
                    &self.lib.db,
                    &self.lib.epoch,
                    "backup_created",
                    None,
                    None,
                    json!({"consistent":true}),
                )?;
                json!({"state":"backed_up","path":dest,"contains":"credential hashes, private task metadata"})
            }
            "history" | "watch" | "audit" => self.lib.history(a)?,
            "operation" => rows(
                &self.lib.db,
                "SELECT * FROM operations WHERE id=?",
                [field(a, "id")?],
            )?
            .pop()
            .ok_or_else(|| fault("operation_not_found", 2))?,
            "borrow" | "request" | "find_request" | "cancel" => {
                crate::requests::dispatch(&mut self.lib, cmd, a, token)?
            }
            "devices" | "register" | "retire" | "delete" => {
                crate::inventory::dispatch(self, cmd, a)?
            }
            "shutdown" => {
                self.stopping = true;
                json!({"state":"stopping","leases":"retained and fenced on restart"})
            }
            _ => return Err(fault("unsupported_coordinator_operation", 6)),
        };
        Ok(
            json!({"schema_version":1,"ok":true,"library_id":self.lib.id,"epoch":self.lib.epoch,"result":result}),
        )
    }
}
pub fn serve(runtime: &Path, test: bool, args: &ServeArgs) -> Result<()> {
    if test != args.fake_fixture.is_some() {
        return Err(fault("test_runtime_requires_fake_fixture", 6));
    }
    let fixture = args.fake_fixture.as_ref().map(PathBuf::from);
    if let Some(p) = &fixture {
        let _: Value = serde_json::from_slice(&fs::read(p)?)?;
    }
    let _lock = lock_runtime(runtime)?;
    let sock = runtime.join("coordinator.sock");
    if sock.as_os_str().as_encoded_bytes().len() >= 104 {
        return Err(fault("unix_socket_path_too_long", 6));
    }
    if runtime.join("restore-in-progress").exists() {
        return Err(fault("restore_incomplete_repeat_offline_restore", 6));
    }
    let manifest = runtime.join("library.json");
    let admin_path = runtime.join("operator.credential");
    let data = args
        .data_dir
        .as_ref()
        .map(PathBuf::from)
        .unwrap_or(home()?.join(".local/share/device-library"));
    let record = if manifest.try_exists()? {
        let v: Value = serde_json::from_slice(&fs::read(&manifest)?)?;
        if v["test"] != test
            || v["data_dir"].as_str()
                != fs::canonicalize(&data)
                    .ok()
                    .as_deref()
                    .and_then(Path::to_str)
        {
            return Err(fault(
                "different_data_directory_requires_offline_migration",
                6,
            ));
        }
        if args.init {
            return Err(fault("already_initialized", 6));
        }
        if !admin_path.try_exists()? {
            return Err(fault("operator_credential_missing", 6));
        }
        Some(v)
    } else if args.init {
        if data.join("ledger.sqlite3").try_exists()? {
            return Err(fault("test_initialization_requires_fresh_ledger", 6));
        }
        None
    } else {
        return Err(fault("runtime_uninitialized", 6));
    };
    if let Ok(meta) = fs::symlink_metadata(&sock) {
        if !meta.file_type().is_socket() {
            return Err(fault("unexpected_socket_path", 6));
        }
        fs::remove_file(&sock)?;
    }
    if !admin_path.try_exists()? {
        private_file(&admin_path, random_id(32)?.as_bytes())?;
    }
    let admin = credential(&admin_path)?;
    let lib = Ledger::open(
        &data,
        args.init,
        args.emulator_capacity,
        record.as_ref().and_then(|r| r["library_id"].as_str()),
    )?;
    if record.is_none() {
        private_file(
            &manifest,
            &serde_json::to_vec(&json!({"library_id":lib.id,"data_dir":lib.dir,"test":test}))?,
        )?;
    }
    let listener = UnixListener::bind(&sock)?;
    fs::set_permissions(&sock, fs::Permissions::from_mode(0o600))?;
    listener.set_nonblocking(true)?;
    let mut next = std::time::Instant::now();
    let service = std::sync::Arc::new(std::sync::Mutex::new(Service {
        observation: Value::Null,
        lib,
        admin,
        fixture,
        host: if test {
            None
        } else {
            Some(crate::host::Host::new())
        },
        stopping: false,
    }));
    let control = if test {
        None
    } else {
        let s = service.clone();
        Some(std::thread::spawn(move || crate::host::control(s)))
    };
    let mut workers: Vec<std::thread::JoinHandle<()>> = Vec::new();
    loop {
        {
            let mut state = service
                .lock()
                .map_err(|_| fault("coordinator_state_unavailable", 6))?;
            if state.stopping {
                break;
            }
            if std::time::Instant::now() >= next {
                if !test {
                    next = std::time::Instant::now() + Duration::from_secs(1);
                } else {
                    let Service {
                        lib,
                        fixture,
                        observation,
                        ..
                    } = &mut *state;
                    *observation = crate::fixture::tick(lib, fixture.as_deref().unwrap()).unwrap_or_else(
                    |e| json!({"complete":false,"capacity_trusted":false,"reason":e.0["reason"]}),
                );
                    next = std::time::Instant::now() + Duration::from_millis(150);
                }
            }
        }
        let (mut s, _) = match listener.accept() {
            Ok(conn) => conn,
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                // Wake on the first connection or when the next control pass is due.
                let delay = next.saturating_duration_since(std::time::Instant::now());
                let mut fd = libc::pollfd {
                    fd: listener.as_raw_fd(),
                    events: libc::POLLIN,
                    revents: 0,
                };
                let ready = unsafe { libc::poll(&mut fd, 1, delay.as_millis().max(1) as i32) };
                if ready < 0 {
                    let e = std::io::Error::last_os_error();
                    if e.kind() != std::io::ErrorKind::Interrupted {
                        return Err(e.into());
                    }
                }
                continue;
            }
            Err(e) => return Err(e.into()),
        };
        s.set_nonblocking(false)?;
        s.set_read_timeout(Some(Duration::from_secs(3)))?;
        s.set_write_timeout(Some(Duration::from_secs(3)))?;
        workers.retain(|w| !w.is_finished());
        if workers.len() >= 32 {
            let _ = writeln!(s, "{}", fault("coordinator_busy", 6).0);
            continue;
        }
        let state = service.clone();
        workers.push(std::thread::spawn(move || {
            let response = read_request(&mut s)
                .and_then(|req| {
                    state
                        .lock()
                        .map_err(|_| fault("coordinator_state_unavailable", 6))?
                        .dispatch(req)
                })
                .unwrap_or_else(|e| e.0);
            let _ = writeln!(s, "{response}");
        }));
    }
    for worker in workers {
        let _ = worker.join();
    }
    if let Some(t) = control {
        let _ = t.join();
    }
    fs::remove_file(sock)?;
    Ok(())
}
