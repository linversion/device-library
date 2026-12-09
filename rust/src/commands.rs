//! Bounded execution of the host tools used by the production adapter.
use crate::runtime::{fault, Result};
use std::{
    io::{Read, Write},
    os::unix::process::CommandExt,
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

pub fn run(command: &mut Command, timeout: Duration, input: Option<Vec<u8>>) -> Result<String> {
    let name = command.get_program().to_string_lossy().into_owned();
    command
        .process_group(0)
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    let mut child = command
        .spawn()
        .map_err(|_| fault(&format!("{name}: command not started"), 5))?;
    if let Some(bytes) = input {
        let mut stdin = child.stdin.take().unwrap();
        thread::spawn(move || {
            let _ = stdin.write_all(&bytes);
        });
    }
    let mut stdout = child.stdout.take().unwrap();
    let reader = thread::spawn(move || {
        let mut data = Vec::new();
        stdout
            .by_ref()
            .take(8 * 1024 * 1024 + 1)
            .read_to_end(&mut data)
            .map(|_| data)
    });
    let end = Instant::now() + timeout;
    loop {
        if let Some(status) = child.try_wait()? {
            if !status.success() {
                return Err(fault(&format!("{name}: command failed"), 5));
            }
            break;
        }
        if Instant::now() >= end {
            unsafe {
                libc::kill(-(child.id() as i32), libc::SIGKILL);
            }
            let _ = child.wait();
            return Err(fault(&format!("{name}: command timed out"), 5));
        }
        thread::sleep(Duration::from_millis(10));
    }
    while !reader.is_finished() {
        if Instant::now() >= end {
            return Err(fault(&format!("{name}: output incomplete"), 5));
        }
        thread::sleep(Duration::from_millis(10));
    }
    let bytes = reader
        .join()
        .map_err(|_| fault("host_tool_output_unavailable", 5))??;
    if bytes.len() > 8 * 1024 * 1024 {
        return Err(fault("host_tool_output_too_large", 5));
    }
    String::from_utf8(bytes).map_err(|_| fault("host_tool_output_invalid", 5))
}
pub fn output(name: &str, args: &[&str]) -> Result<String> {
    run(Command::new(name).args(args), Duration::from_secs(8), None)
}
