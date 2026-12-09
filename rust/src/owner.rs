use crate::runtime::{fault, Result};
use std::collections::HashSet;

#[cfg(target_os = "macos")]
fn info(pid: i32) -> Option<libc::proc_bsdinfo> {
    let mut data = std::mem::MaybeUninit::<libc::proc_bsdinfo>::zeroed();
    let size = std::mem::size_of::<libc::proc_bsdinfo>() as i32;
    let got = unsafe {
        libc::proc_pidinfo(
            pid,
            libc::PROC_PIDTBSDINFO,
            0,
            data.as_mut_ptr().cast(),
            size,
        )
    };
    if got != size {
        return None;
    }
    let data = unsafe { data.assume_init() };
    (data.pbi_pid == pid as u32 && data.pbi_status != 5).then_some(data)
}
#[cfg(target_os = "macos")]
fn parent(pid: i32) -> Option<(i32, String)> {
    let p = info(pid)?.pbi_ppid as i32;
    let data = info(p)?;
    let bytes = if data.pbi_name[0] != 0 {
        &data.pbi_name[..]
    } else {
        &data.pbi_comm[..]
    };
    let bytes: Vec<_> = bytes
        .iter()
        .take_while(|c| **c != 0)
        .map(|c| *c as u8)
        .collect();
    Some((p, String::from_utf8_lossy(&bytes).into_owned()))
}
#[cfg(target_os = "macos")]
pub fn identity(pid: i32) -> Option<String> {
    let p = info(pid)?;
    (p.pbi_uid == unsafe { libc::getuid() } && p.pbi_start_tvsec > 0)
        .then(|| format!("darwin:{}:{}", p.pbi_start_tvsec, p.pbi_start_tvusec))
}
#[cfg(target_os = "linux")]
fn proc_stat(pid: i32) -> Option<(String, Vec<String>)> {
    let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let end = stat.rfind(')')?;
    Some((
        stat[stat.find('(')? + 1..end].into(),
        stat[end + 1..]
            .split_whitespace()
            .map(str::to_owned)
            .collect(),
    ))
}
#[cfg(target_os = "linux")]
fn parent(pid: i32) -> Option<(i32, String)> {
    let p = proc_stat(pid)?.1.get(1)?.parse().ok()?;
    Some((p, proc_stat(p)?.0))
}
#[cfg(target_os = "linux")]
pub fn identity(pid: i32) -> Option<String> {
    use std::os::unix::fs::MetadataExt;
    let fields = proc_stat(pid)?.1;
    if matches!(fields.first()?.as_str(), "Z" | "X")
        || std::fs::metadata(format!("/proc/{pid}")).ok()?.uid() != unsafe { libc::getuid() }
    {
        return None;
    }
    Some(format!(
        "linux:{}:{}",
        std::fs::read_to_string("/proc/sys/kernel/random/boot_id")
            .ok()?
            .trim(),
        fields.get(19)?
    ))
}
pub fn automatic() -> Result<i32> {
    let wrappers="ash bash busybox csh dash doas env fish gmake ionice ksh make nice nohup nu nushell parallel powershell pwsh sh sudo tcsh timeout gtimeout xargs zsh setsid stdbuf unbuffer taskset chronic just ninja";
    let interpreters = regex::Regex::new(
        r"^(python|pypy|node(js)?|ruby|perl|php|lua|javaw?|rscript|osascript|swift)[0-9.]*$",
    )
    .unwrap();
    let mut pid = std::process::id() as i32;
    let mut seen = HashSet::new();
    for _ in 0..128 {
        seen.insert(pid);
        let Some((p, name)) = parent(pid) else { break };
        if p <= 1 || seen.contains(&p) {
            break;
        }
        let name = name.to_lowercase();
        if !wrappers.split_whitespace().any(|n| n == name) && !interpreters.is_match(&name) {
            if identity(p).is_some() {
                return Ok(p);
            }
            break;
        }
        pid = p;
    }
    Err(fault("borrow_session_process_unavailable", 2))
}

#[derive(Clone, Copy, PartialEq)]
pub enum State {
    Alive,
    Exited,
    Unknown,
}
pub fn state(owner: &serde_json::Value) -> State {
    let Some(pid) = owner["pid"]
        .as_i64()
        .and_then(|n| i32::try_from(n).ok())
        .filter(|n| *n > 1)
    else {
        return State::Unknown;
    };
    if let Some(actual) = identity(pid) {
        return if owner["identity"] == actual {
            State::Alive
        } else {
            State::Exited
        };
    }
    if (unsafe { libc::kill(pid, 0) }) < 0
        && std::io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH)
    {
        return State::Exited;
    }
    #[cfg(target_os = "macos")]
    {
        let mut data = std::mem::MaybeUninit::<libc::proc_bsdinfo>::zeroed();
        let sz = std::mem::size_of_val(&data) as i32;
        if unsafe {
            libc::proc_pidinfo(pid, libc::PROC_PIDTBSDINFO, 0, data.as_mut_ptr().cast(), sz)
        } == sz
            && unsafe { data.assume_init() }.pbi_status == 5
        {
            return State::Exited;
        }
    }
    #[cfg(target_os = "linux")]
    if proc_stat(pid).is_some_and(|(_, p)| p.first().is_some_and(|s| s == "Z" || s == "X")) {
        return State::Exited;
    }
    State::Unknown
}
