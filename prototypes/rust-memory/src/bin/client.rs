use serde_json::{json, Value};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::unix::net::UnixStream;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let socket = std::env::args().nth(1).ok_or("expected fixture socket")?;
    let mut stream = UnixStream::connect(socket)?;
    writeln!(
        stream,
        "{}",
        json!({"command":"devices","args":{},"credential":""})
    )?;
    let mut line = Vec::new();
    BufReader::new(stream)
        .take(2 << 20)
        .read_until(b'\n', &mut line)?;
    if line.last() != Some(&b'\n') {
        return Err("incomplete reply".into());
    }
    let reply: Value = serde_json::from_slice(&line)?;
    let mut stdout = io::stdout().lock();
    serde_json::to_writer(&mut stdout, &reply)?;
    writeln!(stdout)?;
    if reply["ok"] != true {
        return Err("query failed".into());
    }
    Ok(())
}
