use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::UnixListener;
use std::path::PathBuf;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let dir = PathBuf::from(
        std::env::args()
            .nth(1)
            .ok_or("expected scratch directory")?,
    );
    let context: Value = serde_json::from_slice(&std::fs::read(dir.join("prototype.json"))?)?;
    let db =
        Connection::open_with_flags(dir.join("ledger.sqlite3"), OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let mut query = db.prepare(include_str!("../../devices.sql"))?;
    let listener = UnixListener::bind(dir.join("coordinator.sock"))?;
    for stream in listener.incoming() {
        let mut stream = stream?;
        let mut line = String::new();
        BufReader::new(&stream).read_line(&mut line)?;
        let request: Value = serde_json::from_str(&line)?;
        let reply = if request["command"] == "devices" {
            let mut devices = Vec::new();
            let mut rows = query.query([])?;
            while let Some(row) = rows.next()? {
                devices.push(json!({
                    "id": row.get::<_, String>(0)?, "alias": row.get::<_, String>(1)?,
                    "kind": row.get::<_, String>(2)?, "state": row.get::<_, String>(3)?,
                    "spec": serde_json::from_str::<Value>(&row.get::<_, String>(4)?)?,
                    "observation": serde_json::from_str::<Value>(&row.get::<_, String>(5)?)?,
                    "observed": row.get::<_, Option<f64>>(6)?, "version": row.get::<_, i64>(7)?,
                    "fence": row.get::<_, i64>(8)?, "attention": Value::Null,
                }));
            }
            json!({"ok":true,"schema_version":1,"library_id":context["library_id"],"epoch":context["epoch"],
                   "result":{"devices":devices,"claims":[],"inventory_complete":context["complete"]}})
        } else {
            json!({"ok":false,"exit_code":2,"reason":"unsupported_prototype_command"})
        };
        writeln!(stream, "{reply}")?;
    }
    Ok(())
}
