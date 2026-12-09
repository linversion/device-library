use crate::runtime::*;
use rusqlite::{params, types::ValueRef, Connection, OptionalExtension, Params};
use serde_json::{json, Value};
use std::{
    fs,
    os::unix::fs::{DirBuilderExt, PermissionsExt},
    path::{Path, PathBuf},
    time::SystemTime,
};

pub fn wall() -> f64 {
    SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
pub fn monotonic() -> f64 {
    let mut t = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut t) };
    t.tv_sec as f64 + t.tv_nsec as f64 / 1e9
}
pub fn rows(db: &Connection, sql: &str, args: impl Params) -> Result<Vec<Value>> {
    let mut stmt = db.prepare(sql)?;
    let names: Vec<String> = stmt.column_names().iter().map(|s| s.to_string()).collect();
    let mut result = Vec::new();
    let mut query = stmt.query(args)?;
    while let Some(r) = query.next()? {
        let mut obj = json!({});
        for (i, k) in names.iter().enumerate() {
            if k == "token_hash" {
                continue;
            }
            obj[k] = match r.get_ref(i)? {
                ValueRef::Null => Value::Null,
                ValueRef::Integer(n) => json!(n),
                ValueRef::Real(x) => json!(x),
                ValueRef::Text(s)
                    if matches!(
                        k.as_str(),
                        "spec" | "body" | "result" | "payload" | "observation"
                    ) =>
                {
                    serde_json::from_slice(s)?
                }
                ValueRef::Text(s) => json!(String::from_utf8_lossy(s)),
                _ => return Err(fault("unsupported_ledger_field", 6)),
            };
        }
        result.push(obj);
    }
    Ok(result)
}
pub fn event(
    db: &Connection,
    epoch: &str,
    kind: &str,
    device: Option<&str>,
    request: Option<&str>,
    payload: Value,
) -> Result<()> {
    db.execute(
        "INSERT INTO events(at,epoch,type,device,request,payload) VALUES(?,?,?,?,?,?)",
        params![wall(), epoch, kind, device, request, payload.to_string()],
    )?;
    Ok(())
}
pub struct Ledger {
    pub db: Connection,
    pub epoch: String,
    pub id: String,
    pub dir: PathBuf,
    pub capacity: i64,
}
impl Ledger {
    pub fn open(
        dir: &Path,
        init: bool,
        capacity: Option<i64>,
        expected: Option<&str>,
    ) -> Result<Self> {
        if capacity.is_some_and(|n| !(1..=64).contains(&n)) {
            return Err(fault("invalid_emulator_capacity", 6));
        }
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(dir)?;
        let path = dir.join("ledger.sqlite3");
        if !path.exists() {
            if !init {
                return Err(fault(
                    "ledger_missing: explicit init or offline restore required",
                    6,
                ));
            }
            private_file(&path, &[])?;
        }
        let mut db = Connection::open(&path)?;
        fs::set_permissions(path, fs::Permissions::from_mode(0o600))?;
        db.execute_batch(
            "PRAGMA foreign_keys=ON;PRAGMA synchronous=FULL;PRAGMA busy_timeout=5000;",
        )?;
        let tx = db.transaction()?;
        let existing: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta')",
            [],
            |r| r.get(0),
        )?;
        if existing {
            let version: Option<String> = tx
                .query_row("SELECT value FROM meta WHERE key='schema'", [], |r| {
                    r.get(0)
                })
                .optional()?;
            if version.as_deref() != Some("1") {
                return Err(fault("unsupported_schema", 6));
            }
        } else if !init {
            return Err(fault("ledger_uninitialized", 6));
        }
        tx.execute_batch(include_str!("schema.sql"))?;
        if !existing {
            tx.execute("INSERT INTO meta VALUES('schema','1'),('library_id',?),('policy','cooperative-v1')",[random_id(16)?])?;
        }
        let id: String =
            tx.query_row("SELECT value FROM meta WHERE key='library_id'", [], |r| {
                r.get(0)
            })?;
        if expected.is_some_and(|x| x != id) {
            return Err(fault("library_id_mismatch", 6));
        }
        let epoch = random_id(16)?;
        let stored: Option<String> = tx
            .query_row(
                "SELECT value FROM meta WHERE key='emulator_capacity'",
                [],
                |r| r.get(0),
            )
            .optional()?;
        let previous = stored.as_deref().and_then(|s| s.parse::<i64>().ok());
        let slots = capacity.or(previous).unwrap_or(3);
        if !(1..=64).contains(&slots)
            || (stored.is_some() && previous.is_none() && capacity.is_none())
        {
            return Err(fault("invalid_emulator_capacity", 6));
        }
        if capacity.is_some() && Some(slots) != previous {
            tx.execute(
                "INSERT OR REPLACE INTO meta VALUES('emulator_capacity',?)",
                [slots.to_string()],
            )?;
            event(
                &tx,
                &epoch,
                "emulator_capacity_configured",
                None,
                None,
                json!({"capacity":slots,"previous":previous}),
            )?;
        }
        tx.execute("INSERT OR REPLACE INTO meta VALUES('epoch',?)", [&epoch])?;
        tx.execute_batch("UPDATE devices SET fence=fence+1,state='quarantined' WHERE id IN (SELECT device FROM leases WHERE state!='closed');
        UPDATE leases SET state='revoked',reason='coordinator_restart' WHERE state!='closed';
        UPDATE operations SET state='unknown' WHERE state IN ('prepared','running','waiting');
        UPDATE requests SET state='cancelled' WHERE state='queued';")?;
        event(
            &tx,
            &epoch,
            "coordinator_started",
            None,
            None,
            json!({"policy":"cooperative-v1","old_operations_require_attestation":true}),
        )?;
        tx.commit()?;
        Ok(Self {
            db,
            id,
            epoch,
            dir: fs::canonicalize(dir)?,
            capacity: slots,
        })
    }
    pub fn history(&self, a: &Value) -> Result<Value> {
        let events=rows(&self.db,"SELECT *, 'cooperative-v1' AS policy_version, ?5 AS actor_uid, strftime('%Y-%m-%dT%H:%M:%S',at,'unixepoch') || printf('.%06d+00:00',cast((at-cast(at as integer))*1000000 AS integer)) AS at_utc FROM events WHERE seq>?1 AND (?2 IS NULL OR device=?2) AND (?3 IS NULL OR lease=?3) AND (?4 IS NULL OR request IN (SELECT id FROM requests WHERE json_extract(body,'$.task')=?4) OR lease IN (SELECT l.id FROM leases l JOIN requests r ON l.request=r.id WHERE json_extract(r.body,'$.task')=?4)) ORDER BY seq LIMIT 1000",params![a["after"].as_i64().unwrap_or(0),a["device"].as_str(),a["lease"].as_str(),a["task"].as_str(),unsafe{libc::getuid()}])?;
        Ok(json!({"events":events,"policy":"cooperative-v1","ordinary_actions":"unobserved"}))
    }
}
impl Ledger {
    pub fn retention(&mut self) -> Result<Value> {
        let cutoff = wall() - 180. * 86400.;
        let tx = self.db.transaction()?;
        let closed = rows(
            &tx,
            "SELECT id,request FROM leases WHERE state='closed' AND closed_at<?",
            [cutoff],
        )?;
        for lease in &closed {
            let lid = lease["id"].as_str().unwrap_or("");
            let req = lease["request"].as_str().unwrap_or("");
            tx.execute(
                "DELETE FROM events WHERE lease=? OR request=?",
                params![lid, req],
            )?;
            for sql in [
                "DELETE FROM meta WHERE key IN (SELECT 'recovery_result:'||id FROM handoffs WHERE lease=?)",
                "DELETE FROM handoffs WHERE lease=?","DELETE FROM operations WHERE lease=?",
                "DELETE FROM leases WHERE id=?","DELETE FROM meta WHERE key='lease_device:'||?"
            ]{tx.execute(sql,[lid])?;}
            tx.execute("DELETE FROM requests WHERE id=?", [req])?;
            tx.execute(
                "DELETE FROM meta WHERE key IN ('request_auth:'||?1,'request_owner:'||?1)",
                [req],
            )?;
        }
        let unlinked=tx.execute("DELETE FROM events WHERE at<? AND lease IS NULL AND request IS NULL AND operation IS NULL",[cutoff])?;
        tx.execute("DELETE FROM bindings WHERE at<? AND device NOT IN (SELECT device FROM leases WHERE state!='closed')",[cutoff])?;
        for r in rows(&tx,"SELECT id FROM requests WHERE state IN ('cancelled','timed_out') AND created<? AND id NOT IN (SELECT request FROM leases)",[cutoff])?{
            let id=r["id"].as_str().unwrap_or("");
            tx.execute("DELETE FROM events WHERE request=?",[id])?;
            tx.execute("DELETE FROM meta WHERE key IN ('request_auth:'||?1,'request_owner:'||?1)",[id])?;
            tx.execute("DELETE FROM requests WHERE id=?",[id])?;
        }
        event(
            &tx,
            &self.epoch,
            "retention_applied",
            None,
            None,
            json!({"unlinked_events":unlinked,"closed_chains":closed.len(),"metadata_days":180,"attachments_days":7}),
        )?;
        tx.commit()?;
        let mut removed = 0;
        let path = self.dir.join("attachments");
        if path.is_dir() {
            for entry in fs::read_dir(path)? {
                let entry = entry?;
                if entry.file_type()?.is_file()
                    && entry
                        .metadata()?
                        .modified()?
                        .elapsed()
                        .is_ok_and(|t| t.as_secs() > 7 * 86400)
                {
                    fs::remove_file(entry.path())?;
                    removed += 1;
                }
            }
        }
        Ok(json!({"closed_chains":closed.len(),"attachments_removed":removed}))
    }
}
