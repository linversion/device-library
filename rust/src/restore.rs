use crate::runtime::*;
use rusqlite::{backup::Backup, Connection, OpenFlags};
use serde_json::{json, Value};
use std::os::unix::fs::PermissionsExt;
use std::{fs, path::Path, time::Duration};
pub fn snapshot(db: &Connection, target: &Path) -> Result<()> {
    private_file(target, &[])?;
    let mut out = Connection::open_with_flags(target, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
    Backup::new(db, &mut out)?.run_to_completion(128, Duration::from_millis(2), None)?;
    Ok(())
}
pub fn run(runtime: &Path, token: &str, dir: &Path, source: &Path) -> Result<Value> {
    if !same_token(token, &credential(&runtime.join("operator.credential"))?) {
        return Err(fault("operator_credential_required", 4));
    }
    let _lock = lock_runtime(runtime).map_err(|e| {
        if e.0["reason"] == "coordinator_already_running" {
            fault("restore_requires_stopped_coordinator", 6)
        } else {
            e
        }
    })?;
    let manifest: Value = serde_json::from_slice(&fs::read(runtime.join("library.json"))?)?;
    let dir = fs::canonicalize(dir)?;
    if manifest["data_dir"].as_str() != dir.to_str() {
        return Err(fault("restore_data_directory_mismatch", 6));
    }
    let db = Connection::open_with_flags(source, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let one = |sql: &str| db.query_row(sql, [], |r| r.get::<_, String>(0));
    if one("PRAGMA integrity_check")? != "ok" {
        return Err(fault("backup_integrity_failed", 6));
    }
    if one("select value from meta where key='schema'")? != "1" {
        return Err(fault("unsupported_schema", 6));
    }
    if manifest["library_id"] != one("select value from meta where key='library_id'")? {
        return Err(fault("restore_library_mismatch", 6));
    }
    let target = dir.join("ledger.sqlite3");
    let stamp = random_id(12)?;
    if target.exists() {
        let saved = dir.join(format!("ledger.before-restore.{stamp}.sqlite3"));
        fs::copy(&target, &saved)?;
        fs::set_permissions(saved, fs::Permissions::from_mode(0o600))?;
    }
    let temp = dir.join(format!("restore.{stamp}.sqlite3"));
    snapshot(&db, &temp)?;
    let dest = Connection::open(&temp)?;
    dest.execute_batch(
        "BEGIN IMMEDIATE;
        UPDATE devices SET state='quarantined',fence=fence+1 WHERE state!='retired';
        UPDATE leases SET state='revoked',reason='backup_restore' WHERE state!='closed';
        UPDATE operations SET state='unknown' WHERE state IN ('prepared','running','waiting');
        UPDATE requests SET state='cancelled' WHERE state='queued'; COMMIT;",
    )?;
    drop(dest);
    let marker = runtime.join("restore-in-progress");
    if !marker.exists() {
        private_file(&marker, b"offline restore must finish before serve\n")?;
    }
    fs::File::open(runtime)?.sync_all()?;
    for suffix in ["-journal", "-wal", "-shm"] {
        let side = dir.join(format!("ledger.sqlite3{suffix}"));
        if side.exists() {
            let archive = dir.join(format!("ledger.before-restore-sidecar.{stamp}{suffix}"));
            fs::rename(side, &archive)?;
            fs::set_permissions(archive, fs::Permissions::from_mode(0o600))?;
        }
    }
    fs::File::open(&temp)?.sync_all()?;
    fs::rename(temp, target)?;
    fs::File::open(&dir)?.sync_all()?;
    fs::remove_file(marker)?;
    fs::File::open(runtime)?.sync_all()?;
    Ok(
        json!({"state":"restored_quarantined","next":"serve then operator reconcile each device with explicit stopped/old-operation attestations"}),
    )
}
