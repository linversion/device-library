use crate::{
    ledger::{event, monotonic, rows, wall, Ledger},
    owner,
    runtime::*,
    service::field,
};
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
pub fn dispatch(lib: &mut Ledger, cmd: &str, a: &Value, token: &str) -> Result<Value> {
    let hash = format!("{:x}", Sha256::digest(token.as_bytes()));
    let tx = lib.db.transaction()?;
    let id = if matches!(cmd, "borrow" | "find_request") {
        if cmd == "borrow" && !a["owner_pid"].as_i64().is_some_and(|n| n > 1) {
            return Err(fault("borrow_requires_owner_pid", 2));
        }
        let (b, s, k) = (
            field(a, "borrower")?,
            field(a, "session")?,
            field(a, "key")?,
        );
        if [b, s, k].contains(&"") || (cmd == "borrow" && token.len() < 32) {
            return Err(fault("identity_and_credential_required", 2));
        }
        let existing: Option<(String, String)> = tx
            .query_row(
                "SELECT id,body FROM requests WHERE borrower=? AND session=? AND request_key=?",
                params![b, s, k],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        let body = &a["body"];
        if let Some((id, stored)) = existing {
            if cmd == "borrow" && serde_json::from_str::<Value>(&stored)? != *body {
                return Err(fault("idempotency_conflict", 2));
            }
            id
        } else {
            if cmd == "find_request" {
                return Err(fault("request_not_found", 2));
            }
            if !body.is_object() {
                return Err(fault("body_must_be_object", 2));
            }
            if !matches!(
                body["kind"].as_str(),
                Some("physical" | "emulator" | "remote-emulator" | "any")
            ) {
                return Err(fault("explicit_kind_required", 2));
            }
            if body["kind"] == "remote-emulator" && body["device"].as_str().is_none() {
                return Err(fault("remote_emulator_requires_device", 2));
            }
            if body.as_object().unwrap().keys().any(|key| {
                !["kind", "requires", "device", "task", "queue_timeout"].contains(&key.as_str())
            }) {
                return Err(fault("unsupported_request_fields", 2));
            }
            if !body["device"].is_null()
                && body["device"].as_str().is_none_or(|v| v.trim().is_empty())
            {
                return Err(fault("device_must_be_nonempty_string", 2));
            }
            if body.get("task").is_some_and(|v| !v.is_string()) {
                return Err(fault("task_must_be_string", 2));
            }
            if body.get("requires").is_some_and(|v| {
                v.as_object().is_none_or(|m| {
                    m.iter().any(|(k, v)| {
                        k.trim().is_empty() || v.is_null() || v.is_array() || v.is_object()
                    })
                })
            }) {
                return Err(fault("requires_must_be_scalar_object", 2));
            }
            let pid = i32::try_from(a["owner_pid"].as_i64().unwrap())
                .map_err(|_| fault("borrower_process_unverifiable", 5))?;
            let identity =
                owner::identity(pid).ok_or_else(|| fault("borrower_process_unverifiable", 5))?;
            let wait = body
                .get("queue_timeout")
                .map_or(Some(3600.), Value::as_f64)
                .filter(|n| *n > 0. && *n <= 86400.)
                .ok_or_else(|| fault("invalid_queue_timeout", 2))?;
            let id = random_id(16)?;
            tx.execute("INSERT INTO requests(id,borrower,session,request_key,body,state,deadline,created) VALUES(?,?,?,?,?,'queued',?,?)",params![id,b,s,k,body.to_string(),monotonic()+wait,wall()])?;
            tx.execute(
                "INSERT INTO meta VALUES(?,?),(?,?)",
                params![
                    format!("request_auth:{id}"),
                    hash,
                    format!("request_owner:{id}"),
                    json!({"pid":pid,"identity":identity}).to_string()
                ],
            )?;
            event(
                &tx,
                &lib.epoch,
                "request_queued",
                None,
                Some(&id),
                json!({"borrower":b,"session":s,"task":body["task"],"kind":body["kind"]}),
            )?;
            id
        }
    } else {
        field(a, "id")?.into()
    };
    let stored: Option<String> = tx
        .query_row(
            "SELECT value FROM meta WHERE key=?",
            [format!("request_auth:{id}")],
            |r| r.get(0),
        )
        .optional()?;
    if !stored.is_some_and(|s| same_token(&s, &hash)) {
        return Err(fault("unauthorized", 4));
    }
    let lease: Option<String> = tx
        .query_row("SELECT id FROM leases WHERE request=?", [&id], |r| r.get(0))
        .optional()?;
    if let Some(ref lid) = lease.as_ref().filter(|_| cmd == "cancel") {
        let current = crate::leases::view(&tx, &lib.epoch, lid)?;
        if current["state"] != "closed" {
            tx.commit()?;
            return crate::leases::dispatch(
                lib,
                "return",
                &json!({"id":lid,"reason":"request_cancelled"}),
                token,
                None,
                None,
            );
        }
    }
    if cmd == "cancel" {
        tx.execute(
            "UPDATE requests SET state='cancelled' WHERE id=? AND state='queued'",
            [&id],
        )?;
        event(
            &tx,
            &lib.epoch,
            "request_cancelled",
            None,
            Some(&id),
            json!({}),
        )?;
    }
    let mut r = rows(&tx, "SELECT * FROM requests WHERE id=?", [&id])?
        .pop()
        .ok_or_else(|| fault("request_not_found", 2))?;
    r["recorded_state"] = r["state"].clone();
    r["effective_state"] = r["state"].clone();
    r["lease"] = Value::Null;
    if let Some(lid) = lease {
        let v = crate::leases::view(&tx, &lib.epoch, &lid)?;
        r["state"] = if v["state"] == "reserved" {
            json!("preparing")
        } else if v["state"] == "closed"
            && matches!(r["recorded_state"].as_str(), Some("failed" | "expired"))
        {
            r["recorded_state"].clone()
        } else {
            v["state"].clone()
        };
        r["effective_state"] = r["state"].clone();
        for k in ["selector", "usable", "reason", "remedy", "attention"] {
            r[k] = v[k].clone();
        }
        r["lease"] = v;
    }
    tx.commit()?;
    Ok(r)
}
