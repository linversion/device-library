//! OpenSSH with pinned host keys, a process-birth-bound remote proxy, and one ADB server per lease.
use crate::{commands, runtime::*, service::field};
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::{SocketAddr, TcpListener, TcpStream},
    os::unix::{
        fs::{DirBuilderExt, PermissionsExt},
        process::CommandExt,
    },
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};
fn err(msg: &str) -> Fault {
    fault(msg, 5)
}
fn port() -> Result<u16> {
    Ok(TcpListener::bind(("127.0.0.1", 0))?.local_addr()?.port())
}
fn listening(p: u16) -> bool {
    TcpStream::connect_timeout(
        &SocketAddr::from(([127, 0, 0, 1], p)),
        Duration::from_millis(150),
    )
    .is_ok()
}
fn selector_ports(selector: &Value) -> Option<(u16, u16)> {
    let parse = |key: &str, prefix: &str| {
        selector[key]
            .as_str()?
            .strip_prefix(prefix)?
            .parse::<u16>()
            .ok()
            .filter(|p| *p != 0)
    };
    Some((
        parse("adb_server_socket", "tcp:127.0.0.1:")?,
        parse("serial", "127.0.0.1:")?,
    ))
}
pub fn endpoints_closed(selector: &Value) -> bool {
    selector_ports(selector).is_some_and(|(server, forward)| {
        [server, forward].iter().all(|port| {
            TcpStream::connect_timeout(
                &SocketAddr::from(([127, 0, 0, 1], *port)),
                Duration::from_millis(200),
            )
            .is_err_and(|e| e.kind() == std::io::ErrorKind::ConnectionRefused)
        })
    })
}
// Query the running server directly. An adb CLI client may launch a new server.
pub fn selector_live(selector: &Value) -> std::io::Result<bool> {
    let (server, _) =
        selector_ports(selector).ok_or_else(|| std::io::Error::other("invalid selector"))?;
    let timeout = Duration::from_millis(400);
    let mut stream =
        TcpStream::connect_timeout(&SocketAddr::from(([127, 0, 0, 1], server)), timeout)?;
    stream.set_read_timeout(Some(timeout))?;
    stream.set_write_timeout(Some(timeout))?;
    stream.write_all(b"000chost:devices")?;
    let mut header = [0; 4];
    stream.read_exact(&mut header)?;
    if &header != b"OKAY" {
        return Ok(false);
    }
    stream.read_exact(&mut header)?;
    let size = std::str::from_utf8(&header)
        .ok()
        .and_then(|s| usize::from_str_radix(s, 16).ok())
        .filter(|n| *n <= 4096)
        .ok_or_else(|| std::io::Error::other("invalid adb reply"))?;
    let mut body = vec![0; size];
    stream.read_exact(&mut body)?;
    let mut lines = std::str::from_utf8(&body).unwrap_or("").lines();
    Ok(lines.next().is_some_and(|l| {
        l.split_whitespace()
            .eq([selector["serial"].as_str().unwrap_or(""), "device"])
    }) && lines.next().is_none())
}
fn quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}
fn safe_dir(p: &Path) -> Result<()> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(p)?;
    Ok(())
}
pub fn validate(s: &Value) -> Result<()> {
    let map = s.as_object().ok_or_else(|| err("spec_must_be_object"))?;
    if map.keys().any(|s| {
        ![
            "host_identity",
            "host_key",
            "avd_identity",
            "avd_name",
            "ssh_target",
            "capabilities",
        ]
        .contains(&s.as_str())
    }) {
        return Err(err("remote_spec_unknown_field"));
    }
    for k in [
        "host_identity",
        "host_key",
        "avd_identity",
        "avd_name",
        "ssh_target",
    ] {
        if field(s, k)?.trim().is_empty() {
            return Err(err("incomplete_identity"));
        }
    }
    let target = field(s, "ssh_target")?;
    validate_target(target)?;
    let key = field(s, "host_key")?;
    if key.contains(['\n', '\r']) || !key.starts_with("ssh-") {
        return Err(err("invalid_host_key"));
    }
    let fingerprint = fingerprint(key)?;
    if Some(fingerprint.as_str()) != s["host_identity"].as_str() {
        return Err(err("host_key_does_not_match_host_identity"));
    }
    Ok(())
}
fn validate_target(target: &str) -> Result<()> {
    if target.starts_with('-')
        || !regex::Regex::new(r"^(?:[A-Za-z0-9._:-]+@)?[A-Za-z0-9._:-]+$")
            .unwrap()
            .is_match(target)
    {
        return Err(err("invalid_ssh_target"));
    }
    Ok(())
}

fn fingerprint(key: &str) -> Result<String> {
    let mut cmd = Command::new("ssh-keygen");
    cmd.args(["-E", "sha256", "-lf", "-"]);
    let digest = commands::run(
        &mut cmd,
        Duration::from_secs(3),
        Some(key.as_bytes().to_vec()),
    )?;
    digest
        .split_whitespace()
        .nth(1)
        .map(str::to_owned)
        .ok_or_else(|| err("invalid_host_key"))
}

pub fn host_key(target: &str) -> Result<Value> {
    validate_target(target)?;
    let config = commands::output("ssh", &["-G", target])?;
    let option = |name: &str| {
        config.lines().find_map(|l| {
            l.split_once(' ')
                .filter(|(k, _)| *k == name)
                .map(|(_, v)| v.trim())
        })
    };
    let host = option("hostname").ok_or_else(|| err("invalid_ssh_target"))?;
    let port = option("port")
        .and_then(|p| p.parse::<u16>().ok())
        .ok_or_else(|| err("invalid_ssh_port"))?;
    validate_target(host)?;
    let lines = commands::output(
        "ssh-keyscan",
        &[
            "-T",
            "5",
            "-p",
            &port.to_string(),
            "-t",
            "ed25519,rsa",
            host,
        ],
    )
    .map_err(|_| err("remote_login_unreachable"))?;
    let keys: Vec<_> = lines
        .lines()
        .filter_map(|line| {
            let mut cols = line.split_whitespace();
            cols.next()?;
            let kind = cols.next()?;
            if !matches!(kind, "ssh-ed25519" | "ssh-rsa") {
                return None;
            }
            Some(format!("{} {}", kind, cols.next()?))
        })
        .collect();
    let key = keys
        .iter()
        .find(|k| k.starts_with("ssh-ed25519 "))
        .or(keys.first())
        .ok_or_else(|| err("remote_login_unreachable"))?;
    Ok(json!({"ssh_target":target,"host_key":key,"host_identity":fingerprint(key)?}))
}

pub fn catalog(target: &str, key: &str) -> Result<Value> {
    validate_target(target)?;
    let host = json!({"ssh_target":target,"host_key":key,"host_identity":fingerprint(key)?});
    if key.contains(['\r', '\n']) || !key.starts_with("ssh-") {
        return Err(err("invalid_host_key"));
    }
    let dir = std::env::temp_dir().join(format!("dl-catalog-{}", random_id(12)?));
    fs::DirBuilder::new().mode(0o700).create(&dir)?;
    let result = (|| {
        let path = known(&host, &dir)?;
        let mut c = ssh(
            &host,
            &path,
            &[
                "-o".into(),
                "ClearAllForwardings=yes".into(),
                "-o".into(),
                "ControlPath=none".into(),
            ],
        )?;
        let peer =
            launch_peer(&mut c, &["catalog"]).map_err(|_| err("remote_auth_or_peer_failed"))?;
        let line = peer
            .output
            .recv_timeout(Duration::from_secs(25))
            .map_err(|_| err("remote_auth_or_peer_failed"))?;
        let rows: Vec<Value> = serde_json::from_str(&line)?;
        let mut devices = Vec::new();
        for row in rows {
            let name = field(&row, "avd_name")?;
            let mut spec = host.clone();
            spec["avd_name"] = json!(name);
            spec["avd_identity"] = json!(field(&row, "avd_identity")?);
            spec["capabilities"] = row["capabilities"].clone();
            devices.push(json!({"kind":"remote-emulator","alias":name,"spec":spec,"instance_birth":row["instance_birth"]}));
        }
        Ok(json!({"devices":devices,"notices":[]}))
    })();
    let _ = fs::remove_dir_all(dir);
    result
}
fn known(s: &Value, root: &Path) -> Result<PathBuf> {
    safe_dir(root)?;
    let path = root.join("known_hosts");
    let target = field(s, "ssh_target")?.rsplit('@').next().unwrap();
    let key = field(s, "host_key")?
        .split_whitespace()
        .take(2)
        .collect::<Vec<_>>()
        .join(" ");
    let text = format!("{target} {key}\n");
    if !path.exists() {
        private_file(&path, text.as_bytes())?
    } else if fs::read_to_string(&path)? != text {
        return Err(err("pinned_host_key_changed"));
    }
    Ok(path)
}
fn ssh(s: &Value, known: &Path, extra: &[String]) -> Result<Command> {
    let mut c = Command::new("ssh");
    c.args([
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
    ])
    .arg(format!(
        "HostKeyAlias={}",
        field(s, "ssh_target")?.rsplit('@').next().unwrap()
    ))
    .arg("-o")
    .arg(format!("UserKnownHostsFile=\"{}\"", known.display()))
    .args(extra)
    .arg(field(s, "ssh_target")?);
    Ok(c)
}
type Lines = std::sync::mpsc::Receiver<String>;

struct PeerSession {
    child: Child,
    input: Option<std::process::ChildStdin>,
    output: Lines,
}
impl Drop for PeerSession {
    fn drop(&mut self) {
        self.input.take();
        reap(&mut self.child);
    }
}
fn reap(child: &mut Child) {
    if matches!(child.try_wait(), Ok(None)) {
        unsafe {
            libc::kill(-(child.id() as i32), libc::SIGKILL);
        }
    }
    let _ = child.wait();
}
fn launch_peer(c: &mut Command, args: &[&str]) -> Result<PeerSession> {
    use std::io::Read;
    // A universal sibling is preferred when the two Macs differ in architecture.
    let sibling = std::env::current_exe()?
        .canonicalize()?
        .with_file_name("device-library-peer");
    let universal = sibling.with_file_name("device-library-peer-universal");
    let mut file = fs::File::open(if universal.is_file() {
        universal
    } else {
        sibling
    })
    .map_err(|_| err("native SSH peer missing from release directory"))?;
    let bytes = file.metadata()?.len();
    if !(1..=16 * 1024 * 1024).contains(&bytes) {
        return Err(err("invalid SSH peer executable"));
    }
    // head consumes exactly the executable. No RPC data is sent before READY.
    let bootstrap = r#"set -eu
umask 077
d=$(/usr/bin/mktemp -d /tmp/dl-peer.XXXXXXXX)
trap '/bin/rm -f "$d/peer"; /bin/rmdir "$d" 2>/dev/null || true' EXIT
/usr/bin/head -c "$1" > "$d/peer"
/bin/chmod 700 "$d/peer"
shift
"$d/peer" --transient "$@"
"#;
    let command = format!(
        "/bin/sh -c {} sh {} {}",
        quote(bootstrap),
        bytes,
        args.iter().map(|s| quote(s)).collect::<Vec<_>>().join(" ")
    );
    c.arg(command);
    let mut child = guarded(c)?
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let input = child.stdin.take().unwrap();
    let out = child.stdout.take().unwrap();
    let (send, recv) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let mut input = input;
        let result = std::io::copy(&mut file, &mut input).map(|_| input);
        let _ = send.send(result);
    });
    let input = match recv.recv_timeout(Duration::from_secs(12)) {
        Ok(Ok(input)) => input,
        _ => {
            reap(&mut child);
            return Err(err("native_peer_upload_failed"));
        }
    };
    let (tx, output) = std::sync::mpsc::sync_channel(2);
    thread::spawn(move || {
        let mut reader = BufReader::new(out);
        loop {
            let mut line = String::new();
            if !matches!(reader.by_ref().take(65536).read_line(&mut line),Ok(n) if n>0)
                || !line.ends_with('\n')
                || tx.send(line).is_err()
            {
                break;
            }
        }
    });
    Ok(PeerSession {
        child,
        input: Some(input),
        output,
    })
}

#[derive(Default)]
pub struct PeerPool(std::sync::Mutex<std::collections::HashMap<String, PeerSession>>);
impl PeerPool {
    pub fn retain(&self, devices: &[Value]) {
        if let Ok(mut peers) = self.0.lock() {
            peers.retain(|k, _| {
                devices
                    .iter()
                    .any(|d| d["id"] == *k && d["kind"] == "remote-emulator")
            });
        }
    }
    fn observe(&self, d: &Value, root: &Path) -> Result<Value> {
        let id = field(d, "id")?;
        let spec = &d["spec"];
        let mut peers = self.0.lock().map_err(|_| err("remote_host_unavailable"))?;
        if !peers.contains_key(id) {
            let path = known(spec, &root.join("remote-hosts").join(id))?;
            let mut c = ssh(
                spec,
                &path,
                &[
                    "-o".into(),
                    "ClearAllForwardings=yes".into(),
                    "-o".into(),
                    "ControlPath=none".into(),
                ],
            )?;
            let session = launch_peer(&mut c, &["observe"])?;
            let ready = session
                .output
                .recv_timeout(Duration::from_secs(8))
                .map_err(|_| err("remote_native_peer_failed_to_start"))?;
            if ready.trim() != "READY" {
                return Err(err("unexpected peer handshake"));
            }
            peers.insert(id.into(), session);
        }
        let session = peers.get_mut(id).unwrap();
        let result = (|| {
            let input = session
                .input
                .as_mut()
                .ok_or_else(|| err("missing peer input"))?;
            writeln!(
                input,
                "{}",
                json!({"avd_name":spec["avd_name"],"avd_identity":spec["avd_identity"]})
            )?;
            input.flush()?;
            let line = session
                .output
                .recv_timeout(Duration::from_secs(8))
                .map_err(|_| err("remote_probe_timeout"))?;
            Ok(serde_json::from_str(&line)?)
        })();
        if result.is_err() {
            peers.remove(id);
        }
        result
    }
}
pub fn probe(d: &Value, root: &Path, peers: &PeerPool) -> Result<Value> {
    let s = &d["spec"];
    let v = peers.observe(d, root)?;
    if v["ok"] != true
        || v["online"] != true
        || v["extra_transports"] == true
        || v["avd_identity"] != s["avd_identity"]
    {
        return Err(err(v["reason"]
            .as_str()
            .unwrap_or("remote_instance_not_verified")));
    }
    let birth = field(&v, "instance_birth")?;
    let port = v["adb_port"]
        .as_u64()
        .filter(|n| (1..=65535).contains(n))
        .ok_or_else(|| err("invalid_remote_port"))?;
    Ok(
        json!({"online":true,"trusted":true,"emulator_running":true,"serial":birth,"transport":port.to_string(),"identity":format!("{}|{}",field(s,"host_identity")?,field(s,"avd_identity")?),"instance_birth":birth,"adb_port":port,"host_identity":s["host_identity"],"avd_identity":s["avd_identity"],"avd_name":s["avd_name"]}),
    )
}
fn exclusive(list: &str, serial: &str) -> bool {
    let mut lines = list.lines().map(str::trim).filter(|l| !l.is_empty());
    lines
        .next()
        .is_some_and(|s| s.starts_with("List of devices attached"))
        && lines
            .next()
            .is_some_and(|s| s.split_whitespace().take(2).eq([serial, "device"]))
        && lines.next().is_none()
}
// The guard owns the tool process and shares its dedicated process group. On
// coordinator death (including SIGKILL) it tears the group down independently.
fn guarded(c: &Command) -> Result<Command> {
    let mut cmd = Command::new(std::env::current_exe()?);
    cmd.arg("__channel_guard")
        .arg(std::process::id().to_string())
        .arg(c.get_program())
        .args(c.get_args())
        .process_group(0);
    for (k, v) in c.get_envs() {
        if let Some(v) = v {
            cmd.env(k, v);
        } else {
            cmd.env_remove(k);
        }
    }
    Ok(cmd)
}
pub fn guard() -> i32 {
    let mut args = std::env::args_os().skip(2);
    let Some(parent) = args
        .next()
        .and_then(|s| s.to_string_lossy().parse::<i32>().ok())
    else {
        return 2;
    };
    let Some(tool) = args.next() else { return 2 };
    if !matches!(tool.to_str(), Some("ssh" | "adb"))
        || unsafe { libc::getppid() } != parent
        || unsafe { libc::getpgrp() } != std::process::id() as i32
    {
        return 2;
    }
    let Ok(mut child) = Command::new(tool).args(args).spawn() else {
        return 6;
    };
    loop {
        if unsafe { libc::getppid() } != parent {
            unsafe {
                libc::kill(0, libc::SIGKILL);
            }
            return 6;
        }
        match child.try_wait() {
            Ok(Some(status)) => return status.code().unwrap_or(6),
            Err(_) => return 6,
            _ => (),
        }
        thread::sleep(Duration::from_millis(100));
    }
}
pub struct Channel {
    proxy: Option<PeerSession>,
    server: Option<Child>,
    control: PathBuf,
    dir: PathBuf,
    target: String,
    pub record: Value,
}
impl Channel {
    pub fn open(d: &Value, obs: &Value, root: &Path, peers: &PeerPool) -> Result<Self> {
        let fresh = probe(d, root, peers)?;
        if &fresh != obs {
            return Err(err("remote_instance_changed"));
        }
        let id = random_id(16)?;
        let dir = std::env::temp_dir().join(format!("dlr-{}", &id[..12]));
        // Use a short private directory for OpenSSH's Unix control socket.
        let dir = Path::new("/tmp").join(dir.file_name().unwrap());
        fs::DirBuilder::new().mode(0o700).create(&dir)?;
        let forward = port()?;
        let server = port()?;
        if forward == server {
            return Err(err("port_collision"));
        }
        let serial = format!("127.0.0.1:{forward}");
        let socket = format!("tcp:127.0.0.1:{server}");
        let mut ch = Self {
            control: dir.join("control"),
            dir,
            proxy: None,
            server: None,
            target: field(&d["spec"], "ssh_target")?.into(),
            record: json!({"id":id,"instance_birth":obs["instance_birth"],"adb_port":obs["adb_port"],"serial":serial,"adb_server_socket":socket,"forward_port":forward,"server_port":server,"host_identity":obs["host_identity"],"avd_identity":obs["avd_identity"]}),
        };
        let key = known(&d["spec"], &ch.dir)?;
        let mut c = ssh(
            &d["spec"],
            &key,
            &[
                "-o".into(),
                "ControlMaster=yes".into(),
                "-o".into(),
                format!("ControlPath={}", ch.control.display()),
            ],
        )?;
        let request = json!({"birth":obs["instance_birth"],"adb_port":obs["adb_port"]}).to_string();
        let proxy = launch_peer(&mut c, &["proxy", &request])?;
        let p = proxy
            .output
            .recv_timeout(Duration::from_secs(12))
            .map_err(|_| err("remote_proxy_timeout"))?
            .trim()
            .parse::<u16>()
            .map_err(|_| err("invalid_proxy_port"))?;
        ch.proxy = Some(proxy);
        commands::output(
            "ssh",
            &[
                "-S",
                ch.control.to_str().unwrap(),
                "-O",
                "forward",
                "-L",
                &format!("127.0.0.1:{forward}:127.0.0.1:{p}"),
                &ch.target,
            ],
        )?;
        let home = ch.dir.join("adb-home");
        safe_dir(&home)?;
        let mut adb = Command::new("adb");
        let listen_socket = format!("tcp:localhost:{server}");
        adb.args([
            "-L",
            &listen_socket,
            "--one-device",
            &serial,
            "server",
            "nodaemon",
        ])
        .env("HOME", home)
        .env("ADB_MDNS", "0")
        .env("ADB_MDNS_AUTO_CONNECT", "0")
        .env("ADB_LOCAL_TRANSPORT_MAX_PORT", "5554")
        .env_remove("ADB_SERVER_SOCKET")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
        ch.server = Some(
            guarded(&adb)?
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()?,
        );
        let until = Instant::now() + Duration::from_secs(5);
        while !listening(server) {
            if Instant::now() > until || ch.server.as_mut().unwrap().try_wait()?.is_some() {
                return Err(err("dedicated_adb_server_failed"));
            }
            thread::sleep(Duration::from_millis(50));
        }
        ch.client(&["connect", &serial])
            .map_err(|e| err(&format!("dedicated adb connect: {}", e.0["reason"])))?;
        let until = Instant::now() + Duration::from_secs(6);
        while !ch.current(&fresh) {
            if Instant::now() > until {
                return Err(err("dedicated_adb_transport_not_exclusive"));
            }
            thread::sleep(Duration::from_millis(150));
        }
        Ok(ch)
    }
    fn client(&self, args: &[&str]) -> Result<String> {
        let mut cmd = Command::new("adb");
        cmd.args(["-L", field(&self.record, "adb_server_socket")?])
            .args(args);
        commands::run(&mut cmd, Duration::from_secs(4), None)
    }
    pub fn current(&mut self, obs: &Value) -> bool {
        for k in [
            "instance_birth",
            "adb_port",
            "host_identity",
            "avd_identity",
        ] {
            if self.record[k] != obs[k] {
                return false;
            }
        }
        self.proxy
            .as_mut()
            .is_some_and(|p| matches!(p.child.try_wait(), Ok(None)))
            && self
                .server
                .as_mut()
                .is_some_and(|p| matches!(p.try_wait(), Ok(None)))
            && self
                .client(&["devices"])
                .is_ok_and(|s| exclusive(&s, self.record["serial"].as_str().unwrap_or("")))
    }
    pub fn selector(&self) -> Value {
        let r = &self.record;
        json!({"kind":"remote-emulator","connection_id":r["id"],"adb_server_socket":r["adb_server_socket"],"serial":r["serial"],"instance_birth":r["instance_birth"],"command_env":{"ADB_SERVER_SOCKET":r["adb_server_socket"]},"sim_use_args":["--device",r["serial"]]})
    }
    pub fn close(&mut self) -> bool {
        let mut ports = Vec::new();
        if self
            .server
            .as_mut()
            .is_some_and(|p| matches!(p.try_wait(), Ok(None)))
        {
            if let Ok(s) = self.client(&["forward", "--list"]) {
                ports.extend(s.lines().filter_map(|l| {
                    l.split_whitespace()
                        .nth(1)?
                        .strip_prefix("tcp:")?
                        .parse::<u16>()
                        .ok()
                }));
            }
            let _ = self.client(&["forward", "--remove-all"]);
        }
        if let Some(mut server) = self.server.take() {
            reap(&mut server);
        }
        self.proxy.take();
        for k in ["server_port", "forward_port"] {
            if let Some(p) = self.record[k].as_u64() {
                ports.push(p as u16)
            }
        }
        let until = Instant::now() + Duration::from_secs(2);
        while ports.iter().any(|p| listening(*p)) {
            if Instant::now() > until {
                return false;
            }
            thread::sleep(Duration::from_millis(40));
        }
        true
    }
}
impl Drop for Channel {
    fn drop(&mut self) {
        self.close();
        let _ = fs::set_permissions(&self.dir, fs::Permissions::from_mode(0o700));
        let _ = fs::remove_dir_all(&self.dir);
    }
}

#[cfg(test)]
mod onboarding_tests {
    use super::*;

    #[test]
    fn discovery_is_pinned_and_leases_keep_their_own_control_socket() {
        let spec = json!({"ssh_target":"user@lab-alias"});
        for control in ["ControlPath=none", "ControlPath=/tmp/lease/control"] {
            let command =
                ssh(&spec, Path::new("/tmp/pin"), &["-o".into(), control.into()]).unwrap();
            let args = command
                .get_args()
                .map(|s| s.to_string_lossy())
                .collect::<Vec<_>>();
            assert!(args.iter().any(|s| s == "HostKeyAlias=lab-alias"));
            assert!(args.iter().any(|s| s == "StrictHostKeyChecking=yes"));
            assert_eq!(
                args.iter()
                    .filter(|s| s.starts_with("ControlPath="))
                    .map(|s| s.as_ref())
                    .collect::<Vec<_>>(),
                [control]
            );
        }
    }
}
