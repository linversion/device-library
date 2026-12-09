//! Registration and transport identity checks shared by preparation and recovery.
use crate::{
    commands::output,
    runtime::{fault, Result},
    service::field,
};
use serde_json::{json, Value};
use std::{collections::BTreeMap, fs, path::Path};
fn invalid(reason: &str) -> crate::runtime::Fault {
    fault(reason, 5)
}

pub fn verify_avd(spec: &Value) -> Result<()> {
    crate::avd_storage::verify(
        field(spec, "avd_name")?,
        Path::new(field(spec, "avd_path")?),
        field(spec, "avd_identity")?,
    )
    .map_err(|e| invalid(&e.to_string()))
}
pub fn adb(obs: &Value, args: &[&str]) -> Result<String> {
    let transport = field(obs, "transport")?;
    if transport.parse::<u64>().is_err() {
        return Err(invalid("ADB transport identity missing"));
    }
    let mut argv = vec!["-t", transport];
    argv.extend(args);
    output("adb", &argv)
}
pub(crate) fn transports() -> Result<Vec<Value>> {
    let raw = output("adb", &["devices", "-l"])?;
    let mut lines = raw.lines();
    if !lines
        .next()
        .is_some_and(|s| s.starts_with("List of devices attached"))
    {
        return Err(invalid("unrecognized adb inventory"));
    }
    let mut seen = std::collections::HashSet::new();
    lines
        .filter(|s| !s.trim().is_empty())
        .map(|s| {
            let mut words = s.split_whitespace();
            let serial = words.next().unwrap();
            let status = words
                .next()
                .ok_or_else(|| invalid("incomplete transport inventory"))?;
            if !seen.insert(serial) {
                return Err(invalid("duplicate adb serial"));
            }
            let transport = words.find_map(|s| s.strip_prefix("transport_id:"));
            Ok(json!({"serial":serial,"online":status=="device","status":status,"transport":transport}))
        })
        .collect()
}
struct Process {
    pid: i32,
    exe: std::path::PathBuf,
    details: String,
}
fn processes() -> Result<BTreeMap<String, Vec<Process>>> {
    let mut map: BTreeMap<String, Vec<Process>> = BTreeMap::new();
    for line in output("ps", &["-axo", "pid=,comm="])?.lines() {
        let Some((pid, exe)) = line.trim().split_once(char::is_whitespace) else {
            continue;
        };
        let path = Path::new(exe.trim());
        let name = path.file_name().and_then(|s| s.to_str()).unwrap_or("");
        if name != "emulator" && !name.starts_with("qemu-system-") {
            continue;
        }
        let details = output("ps", &["eww", "-p", pid, "-o", "command="])?;
        let words: Vec<_> = details.split_whitespace().collect();
        let avd = words
            .windows(2)
            .find(|pair| pair[0] == "-avd")
            .map(|pair| pair[1])
            .or_else(|| words.iter().find_map(|s| s.strip_prefix('@')))
            .ok_or_else(|| invalid("emulator process identity uncertain"))?;
        map.entry(avd.to_string()).or_default().push(Process {
            pid: pid.parse().map_err(|_| invalid("invalid emulator PID"))?,
            exe: path.to_owned(),
            details,
        });
    }
    Ok(map)
}
fn local_observation(
    d: &Value,
    transports: &[Value],
    avds: &BTreeMap<String, Vec<Value>>,
    procs: &BTreeMap<String, Vec<Process>>,
) -> Result<Value> {
    let spec = &d["spec"];
    if d["kind"] == "physical" {
        let serials = spec["serials"]
            .as_array()
            .ok_or_else(|| invalid("missing serial aliases"))?;
        if let Some(t) = transports
            .iter()
            .find(|t| t["online"] == true && serials.contains(&t["serial"]))
        {
            let hw = adb(t, &["shell", "getprop", "ro.serialno"])?;
            if spec["hardware_serial"] != hw.trim()
                || spec["model"] != adb(t, &["shell", "getprop", "ro.product.model"])?.trim()
            {
                return Err(invalid("physical identity mismatch"));
            }
            let mut v = t.clone();
            v["identity"] = json!(hw.trim());
            return Ok(v);
        }
        return Ok(json!({"online":false}));
    }
    verify_avd(spec)?;
    let name = field(spec, "avd_name")?;
    let processes = procs.get(name).map(Vec::as_slice).unwrap_or(&[]);
    let hits = avds.get(name).map(Vec::as_slice).unwrap_or(&[]);
    if processes.len() > 1 || hits.len() > 1 || (!hits.is_empty() && processes.is_empty()) {
        return Err(invalid("emulator instance ambiguous"));
    }
    let mut v = hits
        .first()
        .cloned()
        .unwrap_or_else(|| json!({"online":false}));
    if let Some(proc) = processes.first() {
        let sdk = Path::new(field(spec, "sdk_root")?)
            .canonicalize()?
            .join("emulator");
        let avd = Path::new(field(spec, "avd_path")?).canonicalize()?;
        let marker = format!("ANDROID_AVD_HOME={}", avd.parent().unwrap().display());
        if !proc.exe.canonicalize()?.starts_with(sdk)
            || !proc
                .details
                .trim()
                .split(&marker)
                .nth(1)
                .is_some_and(|rest| rest.is_empty() || rest.starts_with(char::is_whitespace))
        {
            return Err(invalid("running AVD root cannot be proven"));
        }
        v["host_pid"] = json!(proc.pid);
        v["host_birth"] = json!(crate::owner::identity(proc.pid)
            .ok_or_else(|| invalid("emulator process birth unavailable"))?);
        if hits.is_empty() {
            v["booting"] = json!(true)
        }
        if let Some(token) = proc
            .details
            .split_whitespace()
            .find_map(|s| s.strip_prefix("DEVICE_LIBRARY_LAUNCH_ID="))
        {
            v["launch_id"] = json!(token)
        }
    }
    v["identity"] = spec["avd_identity"].clone();
    Ok(v)
}
fn owns_port_pair(proc: &Process, console: u16) -> bool {
    let Some(adb_port) = console.checked_add(1) else {
        return false;
    };
    let Ok(raw) = output(
        "lsof",
        &[
            "-nP",
            "-a",
            "-p",
            &proc.pid.to_string(),
            "-iTCP",
            "-sTCP:LISTEN",
            "-Fn",
        ],
    ) else {
        return false;
    };
    let ports: Vec<u16> = raw
        .lines()
        .filter_map(|s| {
            s.strip_prefix("n127.0.0.1:")
                .or_else(|| s.strip_prefix("n[::1]:"))?
                .parse()
                .ok()
        })
        .collect();
    ports.contains(&console) && ports.contains(&adb_port)
}
fn transport_avd(t: &Value, ps: &BTreeMap<String, Vec<Process>>) -> Result<String> {
    let serial = field(t, "serial")?;
    if t["online"] != true {
        return Err(invalid("offline emulator transport"));
    }
    let raw = output("adb", &["-s", serial, "emu", "avd", "name"]).unwrap_or_default();
    if let Some(name) = raw
        .lines()
        .next()
        .map(str::trim)
        .filter(|s| !s.is_empty() && ps.contains_key(*s))
    {
        return Ok(name.into());
    }
    // A console can refuse its name when launched under a different home.
    // Require both the guest's name and this process's loopback socket pair.
    let console = serial
        .strip_prefix("emulator-")
        .and_then(|s| s.parse::<u16>().ok())
        .ok_or_else(|| invalid("invalid emulator console port"))?;
    let guest = adb(t, &["shell", "getprop", "ro.boot.qemu.avd_name"])?;
    let name = guest.trim();
    let candidates = ps
        .get(name)
        .ok_or_else(|| invalid("emulator guest name not bound to process"))?;
    if candidates.len() != 1 || !owns_port_pair(&candidates[0], console) {
        return Err(invalid("emulator console process not proven"));
    }
    Ok(name.into())
}
pub fn observe(devices: &[Value]) -> Result<Value> {
    let ts = transports()?;
    let procs = processes();
    let mut trusted = procs.is_ok();
    let ps = procs.unwrap_or_default();
    let mut avds: BTreeMap<String, Vec<Value>> = BTreeMap::new();
    let mut instances = Vec::new();
    for t in ts.iter().filter(|t| {
        t["serial"]
            .as_str()
            .is_some_and(|s| s.starts_with("emulator-"))
    }) {
        let Ok(name) = transport_avd(t, &ps) else {
            trusted = false;
            continue;
        };
        let mut obs = t.clone();
        obs["avd"] = json!(name);
        avds.entry(name.clone()).or_default().push(obs.clone());
        obs["key"] = t["serial"].clone();
        instances.push(obs);
    }
    for name in ps.keys().chain(avds.keys()) {
        if ps.get(name).map_or(0, Vec::len) != 1
            || avds.get(name).is_some_and(|v| v.len() > 1)
            || devices
                .iter()
                .filter(|d| d["kind"] == "emulator" && d["spec"]["avd_name"] == *name)
                .count()
                != 1
        {
            trusted = false
        }
    }
    let mut f = json!({"complete":true,"capacity_trusted":trusted,"devices":{},"device_errors":{},"instances":instances});
    for d in devices.iter().filter(|d| d["kind"] != "remote-emulator") {
        let id = field(d, "id")?;
        match local_observation(d, &ts, &avds, &ps) {
            Ok(v) => f["devices"][id] = v,
            Err(e) => {
                f["devices"][id] = json!({"trusted":false});
                f["device_errors"][id] = e.0["reason"].clone();
            }
        }
    }
    Ok(f)
}

pub fn ready(obs: &Value) -> Result<()> {
    if obs["online"] != true || adb(obs, &["shell", "getprop", "sys.boot_completed"])?.trim() != "1"
    {
        return Err(invalid("boot not complete"));
    }
    adb(obs, &["shell", "dumpsys", "window", "windows"])?;
    Ok(())
}
fn flags(policy: &str, pattern: &str) -> Vec<(String, bool)> {
    let re = regex::Regex::new(&format!(r"\b({pattern})\s*[=:]\s*(true|false)\b")).unwrap();
    re.captures_iter(policy)
        .map(|m| (m[1].into(), &m[2] == "true"))
        .collect()
}
fn unlocked(policy: &str) -> bool {
    if flags(policy, "mInputRestricted|isKeyguardSecure|mKeyguardSecure")
        .iter()
        .any(|(_, v)| *v)
    {
        return false;
    }
    let legacy = flags(
        policy,
        "isStatusBarKeyguard|mShowingLockscreen|mKeyguardShowing|isKeyguardShowing",
    );
    if !legacy.is_empty() {
        return legacy.iter().all(|(_, v)| !*v);
    }
    let modern = flags(policy, "inputRestricted|dreaming");
    ["inputRestricted", "dreaming"]
        .iter()
        .all(|name| modern.iter().any(|(k, _)| k == name))
        && modern.iter().all(|(_, v)| !*v)
}
fn layout(obs: &Value) -> Result<Vec<Value>> {
    use std::os::unix::fs::DirBuilderExt;
    let dir = std::env::temp_dir().join(format!("dl-layout-{}", crate::runtime::random_id(12)?));
    fs::DirBuilder::new().mode(0o700).create(&dir)?;
    let result = (|| {
        for attempt in 0..3 {
            let path = dir.join(format!("{attempt}.json"));
            output(
                "android",
                &[
                    "layout",
                    "--device",
                    field(obs, "serial")?,
                    "--full",
                    "--no-idle",
                    "--output",
                    path.to_str().ok_or_else(|| invalid("invalid temp path"))?,
                ],
            )?;
            if !path.exists() {
                std::thread::sleep(std::time::Duration::from_millis(500));
                continue;
            }
            let root: Value = serde_json::from_slice(&fs::read(path)?)?;
            if !(root.is_object() || root.is_array()) {
                return Err(invalid("layout invalid"));
            }
            let mut todo = vec![&root];
            let mut nodes = Vec::new();
            while let Some(node) = todo.pop() {
                if let Some(map) = node.as_object() {
                    if map.contains_key("text") || map.contains_key("resourceId") {
                        nodes.push(node.clone())
                    }
                    todo.extend(map.values())
                }
                if let Some(list) = node.as_array() {
                    todo.extend(list)
                }
            }
            return Ok(nodes);
        }
        Err(invalid("layout output unavailable"))
    })();
    let _ = fs::remove_dir_all(dir);
    result
}
fn button(n: &Value) -> bool {
    n["resourceId"] == "android:id/aerr_close"
}
pub fn recover(d: &Value, obs: &Value, kind: &str) -> Result<Value> {
    let spec = &d["spec"];
    if kind == "wake" {
        if d["kind"] != "physical"
            || spec["model"] != "Pixel 7"
            || spec["lock_policy"] != "no-credential-wake"
        {
            return Err(invalid("wake policy not registered"));
        }
        let dump = adb(obs, &["shell", "dumpsys", "lock_settings"]).unwrap_or_default();
        let types = regex::Regex::new(r"\bCredentialType:\s*(\w+)").unwrap();
        let quality = regex::Regex::new(r"\bQuality:\s*(\d+)").unwrap();
        let pol = adb(obs, &["shell", "dumpsys", "window", "policy"])?;
        if types.captures_iter(&dump).any(|c| &c[1] != "NONE")
            || (!types.is_match(&dump)
                && quality
                    .captures_iter(&dump)
                    .any(|c| c[1].parse::<u64>() != Ok(0)))
            || flags(&pol, "isKeyguardSecure|mKeyguardSecure|keyguardSecure")
                .iter()
                .any(|(_, v)| *v)
        {
            return Err(invalid("credential_policy_conflict"));
        }
        adb(obs, &["shell", "input", "keyevent", "KEYCODE_WAKEUP"])?;
        adb(obs, &["shell", "wm", "dismiss-keyguard"])?;
        let until = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while !unlocked(&adb(obs, &["shell", "dumpsys", "window", "policy"])?) {
            if std::time::Instant::now() >= until {
                return Err(invalid("unlock not verified"));
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
    } else if kind == "close-system-anr" && d["kind"] == "emulator" {
        let nodes = layout(obs)?;
        let window = adb(obs, &["shell", "dumpsys", "window", "windows"])?;
        let (x, y) = anr_close_target(&window, &nodes)?;
        adb(
            obs,
            &["shell", "input", "tap", &x.to_string(), &y.to_string()],
        )?;
        if layout(obs)?.iter().any(button) {
            return Err(invalid("ANR Close did not clear dialog"));
        }
    } else {
        return Err(invalid("unsupported recovery"));
    }
    ready(obs)?;
    Ok(
        json!({"interrupted":kind=="close-system-anr","baseline":"retained; borrower actions unobserved","verified":if kind=="wake"{"explicit unlocked keyguard fields; health checked"}else{"Android system ANR resource/window/package; Close cleared; health checked"}}),
    )
}
pub fn prepare(d: &Value, obs: &Value) -> Result<Value> {
    let mut actions = Vec::new();
    let kind = if d["kind"] == "physical"
        && d["spec"]["model"] == "Pixel 7"
        && d["spec"]["lock_policy"] == "no-credential-wake"
    {
        Some("wake")
    } else if d["kind"] == "emulator" && layout(obs)?.iter().any(button) {
        Some("close-system-anr")
    } else {
        None
    };
    if let Some(k) = kind {
        let mut v = recover(d, obs, k)?;
        v["kind"] = json!(k);
        actions.push(v)
    }
    ready(obs)?;
    Ok(json!({"healthy":true,"recoveries":actions}))
}
pub fn launch(d: &Value, token: &str) -> Result<()> {
    use std::{
        os::unix::process::CommandExt,
        process::{Command, Stdio},
        time::{Duration, Instant},
    };
    let spec = &d["spec"];
    verify_avd(spec)?;
    let root = Path::new(field(spec, "avd_path")?).canonicalize()?;
    let sdk = Path::new(field(spec, "sdk_root")?).canonicalize()?;
    let mut c = Command::new("android")
        .args(["emulator", "start", field(spec, "avd_name")?])
        .env("DEVICE_LIBRARY_LAUNCH_ID", token)
        .env("ANDROID_AVD_HOME", root.parent().unwrap())
        .env("ANDROID_HOME", &sdk)
        .env("ANDROID_SDK_ROOT", sdk)
        .process_group(0)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()?;
    let end = Instant::now() + Duration::from_secs(120);
    loop {
        if let Some(status) = c.try_wait()? {
            return if status.success() {
                Ok(())
            } else {
                Err(invalid("emulator launch returned failure"))
            };
        }
        if Instant::now() > end {
            let _ = c.kill();
            let _ = c.wait();
            return Err(invalid("emulator launch outcome uncertain"));
        }
        std::thread::sleep(Duration::from_millis(100))
    }
}
pub fn stop(d: &Value, obs: &Value) -> Result<()> {
    if d["kind"] != "emulator"
        || obs["online"] != true
        || obs["identity"] != d["spec"]["avd_identity"]
    {
        return Err(invalid("emulator stop identity unverified"));
    }
    // Bind to the verified ADB transport so a recycled serial cannot redirect the stop.
    let pid = obs["host_pid"]
        .as_i64()
        .and_then(|n| i32::try_from(n).ok())
        .filter(|p| *p > 1)
        .ok_or_else(|| invalid("emulator owner PID unavailable"))?;
    let birth = field(obs, "host_birth")?;
    if crate::owner::identity(pid).as_deref() != Some(birth) {
        return Err(invalid("emulator process birth changed"));
    }
    // Graceful host termination is tied to the registered process, even when
    // the ADB serial has already disappeared. The caller verifies absence.
    if unsafe { libc::kill(pid, libc::SIGTERM) } != 0 {
        return Err(invalid("emulator stop failed"));
    }
    Ok(())
}

fn anr_close_target(window: &str, nodes: &[Value]) -> Result<(i32, i32)> {
    if !regex::Regex::new(r"(?i)(?:Application Not Responding|ANR):?\s+(?:com\.android\.systemui|system_server|system|android)(?:[\s}]|$)").unwrap().is_match(window){return Err(invalid("system ANR window not verified"))}
    let os = |n: &Value| {
        n.get("package")
            .or(n.get("packageName"))
            .is_some_and(|p| p == "android")
    };
    let text = regex::Regex::new(
        r"(?i)(?:System UI|system process).*?(?:isn't responding|not responding)",
    )
    .unwrap();
    let hits: Vec<_> = nodes
        .iter()
        .filter(|n| os(n) && button(n) && n["enabled"] == true)
        .collect();
    if hits.len() != 1
        || !nodes
            .iter()
            .any(|n| os(n) && text.is_match(n["text"].as_str().unwrap_or("")))
    {
        return Err(invalid("system ANR Close identity not verified"));
    }
    let b = &hits[0]["bounds"];
    let mut coords = [0i32; 4];
    for (i, k) in ["left", "top", "right", "bottom"].iter().enumerate() {
        coords[i] = b
            .get(*k)
            .or_else(|| b.get(i))
            .and_then(Value::as_u64)
            .and_then(|v| i32::try_from(v).ok())
            .ok_or_else(|| invalid("invalid Close bounds"))?;
    }
    let [x, y, r, z] = coords;
    if r <= x || z <= y {
        return Err(invalid("invalid Close bounds"));
    }
    Ok((x + (r - x) / 2, y + (z - y) / 2))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn android_15_unlock_requires_both_observations() {
        assert!(unlocked("inputRestricted=false dreaming=false"));
        assert!(!unlocked("inputRestricted=false"));
        assert!(!unlocked("inputRestricted=false dreaming=true"));
        assert!(!unlocked("mShowingLockscreen=false isKeyguardSecure=true"));
    }
    #[test]
    fn anr_close_requires_system_window_resource_and_unique_enabled_target() {
        let message = json!({"package":"android","text":"System UI isn't responding"});
        let button = json!({"packageName":"android","resourceId":"android:id/aerr_close","enabled":true,"bounds":[20,10,80,30]});
        let window = "mCurrentFocus=Window{a ANR: com.android.systemui}";
        assert_eq!(
            anr_close_target(window, &[message.clone(), button.clone()]).unwrap(),
            (50, 20)
        );
        assert!(
            anr_close_target("ANR: com.example.app", &[message.clone(), button.clone()]).is_err()
        );
        assert!(
            anr_close_target(window, &[message.clone(), button.clone(), button.clone()]).is_err()
        );
        let mut different = button.clone();
        different["packageName"] = json!("com.example.app");
        assert!(anr_close_target(window, &[message.clone(), different]).is_err());
        let mut disabled = button;
        disabled["enabled"] = json!(false);
        assert!(anr_close_target(window, &[message, disabled]).is_err());
    }
}
