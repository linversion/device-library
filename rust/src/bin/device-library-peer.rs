//! Transient macOS SSH peer. It never runs Android tools or starts or stops an emulator.
#[path = "../avd_storage.rs"]
mod avd_storage;
use serde_json::{json, Value};
use std::{
    collections::BTreeSet,
    env, fs,
    io::{self, BufRead, Write},
    net::{Shutdown, TcpListener, TcpStream},
    path::{Path, PathBuf},
    process::Command,
    thread,
    time::{Duration, Instant},
};
fn err(s: &str) -> io::Error {
    io::Error::other(s)
}
fn field<'a>(v: &'a Value, k: &str) -> io::Result<&'a str> {
    v[k].as_str().ok_or_else(|| err("invalid request"))
}
fn command(tool: &str, args: &[&str]) -> io::Result<String> {
    let out = Command::new(tool).args(args).output()?;
    if !out.status.success() {
        return Err(err("process inventory unavailable"));
    }
    String::from_utf8(out.stdout).map_err(|_| err("invalid process inventory"))
}
#[cfg(target_os = "macos")]
fn birth(pid: i32) -> io::Result<String> {
    let mut v = std::mem::MaybeUninit::<libc::proc_bsdinfo>::zeroed();
    let size = std::mem::size_of_val(&v) as i32;
    if unsafe { libc::proc_pidinfo(pid, libc::PROC_PIDTBSDINFO, 0, v.as_mut_ptr().cast(), size) }
        != size
    {
        return Err(err("process birth unavailable"));
    }
    let v = unsafe { v.assume_init() };
    if v.pbi_uid != unsafe { libc::getuid() } || v.pbi_pid != pid as u32 || v.pbi_status == 5 {
        return Err(err("process identity unavailable"));
    }
    Ok(format!(
        "darwin:{pid}:{}:{}",
        v.pbi_start_tvsec, v.pbi_start_tvusec
    ))
}
#[cfg(not(target_os = "macos"))]
fn birth(_: i32) -> io::Result<String> {
    Err(err("remote peer requires macOS"))
}
fn adb_port(pid: i32) -> io::Result<u16> {
    let ports = command(
        "/usr/sbin/lsof",
        &["-nP", "-a", "-p", &pid.to_string(), "-iTCP", "-sTCP:LISTEN"],
    )?;
    let odds: BTreeSet<_> = ports
        .split_whitespace()
        .filter_map(|s| {
            let (host, port) = s.split_once(':')?;
            if host != "127.0.0.1" && host != "*" {
                return None;
            }
            port.parse::<u16>().ok()
        })
        .filter(|p| p % 2 == 1)
        .collect();
    if odds.len() != 1 {
        return Err(err("instance adb port missing or ambiguous"));
    }
    Ok(*odds.first().unwrap())
}
fn probe(req: &Value) -> io::Result<Value> {
    let name = field(req, "avd_name")?;
    let identity = field(req, "avd_identity")?;
    if name.is_empty()
        || name.starts_with('-')
        || !name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._+-".contains(&c))
    {
        return Err(err("invalid avd name"));
    }
    let mut roots = BTreeSet::new();
    for p in [
        env::var_os("ANDROID_AVD_HOME").map(PathBuf::from),
        env::var_os("HOME").map(|s| PathBuf::from(s).join(".android/avd")),
    ]
    .into_iter()
    .flatten()
    {
        let p = p.join(format!("{name}.ini"));
        if p.is_file() {
            roots.insert(p.canonicalize()?);
        }
    }
    if roots.len() != 1 {
        return Err(err("AVD descriptor missing or ambiguous"));
    }
    let desc = fs::read_to_string(roots.first().unwrap())?;
    let paths: Vec<_> = desc
        .lines()
        .filter_map(|s| s.split_once('='))
        .filter(|(k, _)| k.trim() == "path")
        .map(|(_, v)| Path::new(v.trim()))
        .collect();
    if paths.len() != 1 || !paths[0].is_absolute() {
        return Err(err("AVD descriptor path missing or ambiguous"));
    }
    avd_storage::verify_descriptor(roots.first().unwrap(), &paths[0].canonicalize()?, identity)?;
    let raw = command("/bin/ps", &["-axo", "pid=,command="])?;
    let mut hits = Vec::new();
    for line in raw.lines() {
        let mut words = line.split_whitespace();
        let Some(pid) = words.next().and_then(|s| s.parse::<i32>().ok()) else {
            continue;
        };
        let Some(exe) = words
            .next()
            .and_then(|s| Path::new(s).file_name())
            .and_then(|s| s.to_str())
        else {
            continue;
        };
        if !exe.starts_with("qemu-system-") && exe != "emulator" {
            continue;
        }
        let args: Vec<_> = words.collect();
        if args.windows(2).any(|w| w == ["-avd", name])
            || args.iter().any(|w| w.strip_prefix('@') == Some(name))
        {
            hits.push(pid)
        }
    }
    if hits.len() != 1 {
        return Err(err("running emulator process missing or ambiguous"));
    }
    let pid = hits[0];
    let before = birth(pid)?;
    let port = adb_port(pid)?;
    if birth(pid)? != before {
        return Err(err("emulator changed during observation"));
    }
    Ok(
        json!({"ok":true,"online":true,"avd_identity":identity,"instance_birth":before,"adb_port":port,"extra_transports":false,"emulator_running":true}),
    )
}
fn catalog() -> io::Result<Vec<Value>> {
    let roots: BTreeSet<_> = [
        env::var_os("ANDROID_AVD_HOME").map(PathBuf::from),
        env::var_os("HOME").map(|p| PathBuf::from(p).join(".android/avd")),
    ]
    .into_iter()
    .flatten()
    .filter_map(|p| p.canonicalize().ok())
    .collect();
    let mut devices = Vec::new();
    for root in roots {
        for entry in fs::read_dir(root)? {
            let path = entry?.path();
            if path.extension().is_none_or(|ext| ext != "ini") {
                continue;
            }
            let Some(name) = path.file_stem().and_then(|s| s.to_str()) else {
                continue;
            };
            let Ok(text) = fs::read_to_string(&path) else {
                continue;
            };
            let prop = |k: &str| {
                text.lines()
                    .filter_map(|l| l.split_once('='))
                    .find(|(key, _)| key.trim() == k)
                    .map(|(_, v)| v.trim())
            };
            let Some(storage) = prop("path") else {
                continue;
            };
            let Ok(identity) = avd_storage::identity(Path::new(storage)) else {
                continue;
            };
            let api = prop("target").and_then(|v| v.strip_prefix("android-"));
            let caps = api.map_or_else(|| json!({}), |v| json!({"api":v}));
            let mut row = json!({"avd_name":name,"avd_identity":identity,"capabilities":caps});
            if let Ok(observation) = probe(&row) {
                row["instance_birth"] = observation["instance_birth"].clone();
                devices.push(row);
            }
        }
    }
    devices.sort_by_key(|row| row["avd_name"].as_str().unwrap_or_default().to_owned());
    Ok(devices)
}

fn proxy(req: &Value) -> io::Result<()> {
    let expected = field(req, "birth")?.to_owned();
    let pid = expected
        .split(':')
        .nth(1)
        .and_then(|s| s.parse::<i32>().ok())
        .filter(|n| *n > 1)
        .ok_or_else(|| err("invalid instance birth"))?;
    let port = req["adb_port"]
        .as_u64()
        .and_then(|n| u16::try_from(n).ok())
        .filter(|n| *n > 0)
        .ok_or_else(|| err("invalid instance port"))?;
    let current = || birth(pid).is_ok_and(|s| s == expected);
    if !current() || adb_port(pid)? != port {
        return Err(err("remote instance changed"));
    }
    let listener = TcpListener::bind(("127.0.0.1", 0))?;
    listener.set_nonblocking(true)?;
    println!("{}", listener.local_addr()?.port());
    io::stdout().flush()?;
    let until = Instant::now() + Duration::from_secs(20);
    let mut downstream = loop {
        if !current() || Instant::now() >= until {
            return Err(err("proxy expired"));
        }
        match listener.accept() {
            Ok((s, _)) => break s,
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(40))
            }
            Err(e) => return Err(e),
        }
    };
    downstream.set_nonblocking(false)?;
    drop(listener);
    if !current() || adb_port(pid)? != port {
        return Err(err("remote instance changed"));
    }
    let mut upstream =
        TcpStream::connect_timeout(&([127, 0, 0, 1], port).into(), Duration::from_secs(3))?;
    if !current() {
        return Err(err("remote instance changed"));
    }
    let watch = expected.clone();
    thread::spawn(move || loop {
        if !birth(pid).is_ok_and(|s| s == watch) {
            std::process::exit(3)
        }
        thread::sleep(Duration::from_millis(100));
    });
    let mut a = downstream.try_clone()?;
    let mut b = upstream.try_clone()?;
    let pump = thread::spawn(move || {
        let _ = io::copy(&mut a, &mut b);
        let _ = a.shutdown(Shutdown::Both);
        let _ = b.shutdown(Shutdown::Both);
    });
    let _ = io::copy(&mut upstream, &mut downstream);
    let _ = upstream.shutdown(Shutdown::Both);
    let _ = downstream.shutdown(Shutdown::Both);
    let _ = pump.join();
    Ok(())
}
fn main_impl() -> io::Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    // The bootstrap only removes its own private temporary executable.
    if args.first().map(String::as_str) != Some("--transient") {
        return Err(err("requires a transient SSH session"));
    }
    let path = env::current_exe()?.canonicalize()?;
    let dir = path
        .parent()
        .ok_or_else(|| err("missing staging directory"))?;
    if dir.parent() != Some(Path::new("/tmp").canonicalize()?.as_path())
        || !dir
            .file_name()
            .unwrap_or_default()
            .to_string_lossy()
            .starts_with("dl-peer.")
        || path.file_name().unwrap_or_default() != "peer"
    {
        return Err(err("unexpected staging directory"));
    }
    fs::remove_file(&path)?;
    fs::remove_dir(dir)?;
    match args.get(1).map(String::as_str) {
        Some("catalog") => {
            println!("{}", serde_json::to_string(&catalog()?)?);
            Ok(())
        }
        Some("observe") => {
            println!("READY");
            io::stdout().flush()?;
            for line in io::stdin().lock().lines() {
                let req: Value = serde_json::from_str(&line?)?;
                let out =
                    probe(&req).unwrap_or_else(|e| json!({"ok":false,"reason":e.to_string()}));
                println!("{out}");
                io::stdout().flush()?;
            }
            Ok(())
        }
        Some("proxy") => proxy(&serde_json::from_str(
            args.get(2).ok_or_else(|| err("missing proxy request"))?,
        )?),
        _ => Err(err("invalid peer operation")),
    }
}
fn main() {
    if let Err(e) = main_impl() {
        eprintln!("{e}");
        std::process::exit(2)
    }
}
