use crate::{
    ledger::{monotonic, rows, wall, Ledger},
    runtime::*,
    service::field,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
fn one(db: &Connection, sql: &str, id: &str, missing: &str) -> Result<Value> {
    rows(db, sql, [id])?.pop().ok_or_else(|| fault(missing, 2))
}
pub fn audit(
    db: &Connection,
    epoch: &str,
    kind: &str,
    l: &Value,
    op: Option<&str>,
    payload: Value,
) -> Result<()> {
    db.execute(
        "INSERT INTO events(at,epoch,type,device,lease,operation,payload) VALUES(?,?,?,?,?,?,?)",
        params![
            wall(),
            epoch,
            kind,
            l["device"].as_str(),
            l["id"].as_str(),
            op,
            payload.to_string()
        ],
    )?;
    Ok(())
}
fn validity(db: &Connection, epoch: &str, l: &Value) -> Result<(Value, Value)> {
    if l["state"] != "active" {
        return Ok((l["state"].clone(), l["reason"].clone()));
    }
    let fence: Option<i64> = db
        .query_row(
            "SELECT fence FROM devices WHERE id=?",
            [l["device"].as_str()],
            |r| r.get(0),
        )
        .optional()?;
    Ok(if l["epoch"] != epoch || l["fence"].as_i64() != fence {
        (json!("fenced"), json!("lease_fenced"))
    } else if l["deadline"].as_f64().unwrap_or(0.) <= monotonic() {
        (json!("expired"), json!("lease_expired"))
    } else {
        (json!("active"), Value::Null)
    })
}
/// Check the same fence/deadline conditions as the detailed lease view without
/// collecting device descriptions, request bodies, or action explanations.
pub fn has_menu_attention(db: &Connection, epoch: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM devices d LEFT JOIN leases l ON l.device=d.id AND l.state!='closed'
         WHERE d.state!='retired' AND (d.state='quarantined' OR l.state IN ('revoked','expired','fenced')
         OR (l.state='active' AND (l.epoch IS NOT ?1 OR l.fence IS NOT d.fence OR coalesce(l.deadline,0)<=?2))))",
        params![epoch, monotonic()], |row| row.get(0),
    )?)
}
pub fn attention(db: &Connection, epoch: &str, id: &str) -> Result<Value> {
    let Some(l) = rows(
        db,
        "SELECT * FROM leases WHERE device=? AND state!='closed'",
        [id],
    )?
    .pop() else {
        return Ok(Value::Null);
    };
    let (state, reason) = validity(db, epoch, &l)?;
    if !matches!(state.as_str(), Some("expired" | "fenced" | "revoked")) {
        return Ok(Value::Null);
    }
    let op=rows(db,"SELECT * FROM operations WHERE lease=? AND kind='auto-reclaim' ORDER BY created DESC LIMIT 1",[field(&l,"id")?])?.pop().unwrap_or(Value::Null);
    let req = one(
        db,
        "SELECT body FROM requests WHERE id=?",
        field(&l, "request")?,
        "request_not_found",
    )?;
    Ok(
        json!({"state":if matches!(op["state"].as_str(),Some("running"|"waiting")){"reclaim_pending"}else{"manual_intervention_required"},"lease":l["id"],"request":l["request"],"borrower":l["borrower"],"session":l["session"],"task":req["body"]["task"],"reason":reason,"occupancy_retained":true,"message":"Lease unusable; stop all direct actions and streams. Occupancy remains reserved until verified safe.","remedy":"Stop all direct actions/streams, return the lease with --stopped; ask the operator to verify unknown coordinator operations before reconciliation.","reclaim":op}),
    )
}
pub fn view(db: &Connection, epoch: &str, id: &str) -> Result<Value> {
    let mut l = one(db, "SELECT * FROM leases WHERE id=?", id, "lease_not_found")?;
    let req = one(
        db,
        "SELECT body FROM requests WHERE id=?",
        field(&l, "request")?,
        "request_not_found",
    )?;
    l["task"] = json!(req["body"]["task"].as_str().unwrap_or(""));
    let raw = l["state"].clone();
    let (mut state, mut reason) = validity(db, epoch, &l)?;
    let pending = rows(
        db,
        "SELECT * FROM handoffs WHERE lease=? AND state!='completed'",
        [id],
    )?
    .pop();
    let remain = if state == "active" {
        (l["deadline"].as_f64().unwrap_or(0.) - monotonic()).max(0.)
    } else {
        0.
    };
    if state == "active" && pending.is_some() {
        state = json!("recovering");
        reason = json!("recovery_handoff_pending");
    }
    let remote: Option<String> = db
        .query_row(
            "SELECT value FROM meta WHERE key='remote_selector:'||?",
            [id],
            |r| r.get(0),
        )
        .optional()?;
    let selector: Option<Value> = remote.map(|v| serde_json::from_str(&v)).transpose()?;
    if state == "active"
        && selector
            .as_ref()
            .is_some_and(|v| !crate::remote::selector_live(v).unwrap_or(false))
    {
        state = json!("fenced");
        reason = json!("remote_connection_unproven");
    }
    l["recorded_state"] = raw;
    l["reason"] = reason;
    l["state"] = state.clone();
    l["effective_state"] = state.clone();
    l["usable"] = json!(state == "active");
    l["selector"] = if state == "active" {
        one(
            db,
            "SELECT observation FROM devices WHERE id=?",
            field(&l, "device")?,
            "device_not_found",
        )?["observation"]
            .clone()
    } else {
        json!({})
    };
    if state == "active" {
        if let Some(selector) = selector {
            l["selector"] = selector;
        }
    }
    l["remaining_seconds"] = json!(remain);
    l["deadline_utc"] = if remain > 0. {
        json!(db.query_row(
            "SELECT strftime('%Y-%m-%dT%H:%M:%f+00:00',?,'unixepoch')",
            [wall() + remain],
            |r| r.get::<_, String>(0)
        )?)
    } else {
        Value::Null
    };
    for k in ["start", "heartbeat", "deadline", "maximum"] {
        let v = l.as_object_mut().unwrap().remove(k).unwrap_or_default();
        l[format!("{k}_monotonic")] = v;
    }
    l["renewal_required"] = json!(false);
    let owner: Option<String> = db
        .query_row(
            "SELECT value FROM meta WHERE key='request_owner:'||?",
            [field(&l, "request")?],
            |r| r.get(0),
        )
        .optional()?;
    let remote_kind: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM devices WHERE id=? AND kind='remote-emulator')",
        [l["device"].as_str()],
        |r| r.get(0),
    )?;
    l["automatic_return"] = json!(if remote_kind && owner.is_some() {
        "close_connection_only; emulator_keeps_running"
    } else if owner.is_some() {
        "stop_emulator; physical_requires_attestation"
    } else {
        "unavailable_without_owner"
    });
    l["owner_process"] = owner
        .map(|s| serde_json::from_str(&s))
        .transpose()?
        .unwrap_or(Value::Null);
    l["attention"] = if let Some(d) = l["device"].as_str().filter(|_| state != "closed") {
        attention(db, epoch, d)?
    } else {
        Value::Null
    };
    if state == "closed" && l["device"].is_null() {
        l["device"] = json!(db
            .query_row(
                "SELECT value FROM meta WHERE key='lease_device:'||?",
                [id],
                |r| r.get::<_, String>(0)
            )
            .optional()?);
    }
    l["remedy"]=match state.as_str(){
        Some("expired"|"fenced"|"revoked"|"returning")=>json!("Stop all direct actions/streams; return LEASE_ID --stopped. Ask the operator to verify unknown coordinator operations if quarantined."),
        Some("closed")=>json!("This loan ended; discard its selector and use a fresh request key for a new loan."),
        Some("recovering")=>json!(format!("Pause direct actions; acknowledge handoff {} --state paused; continue only after resume_permitted=true.",pending.and_then(|h|h["id"].as_str().map(str::to_owned)).unwrap_or_default())),_=>Value::Null};
    Ok(l)
}
pub fn close(db: &Connection, epoch: &str, l: &Value, reason: &str) -> Result<()> {
    let id = field(l, "id")?;
    let device = field(l, "device")?;
    db.execute("UPDATE meta SET value=json_set(value,'$.closed',json('true')) WHERE key='remote_connection:'||(SELECT json_extract(value,'$.connection_id') FROM meta WHERE key='remote_selector:'||?)",[id])?;
    db.execute(
        "UPDATE leases SET state='closed',closed_at=?,reason=? WHERE id=?",
        params![wall(), reason, id],
    )?;
    db.execute(
        "UPDATE requests SET state='closed' WHERE id=?",
        [field(l, "request")?],
    )?;
    db.execute(
        "UPDATE devices SET state='available',fence=fence+1 WHERE id=?",
        [device],
    )?;
    audit(db, epoch, "lease_closed", l, None, json!({"reason":reason}))?;
    Ok(())
}
pub fn dispatch(
    lib: &mut Ledger,
    cmd: &str,
    a: &Value,
    token: &str,
    fixture: Option<&Value>,
    mut host: Option<&mut crate::host::Host>,
) -> Result<Value> {
    let tx = lib.db.transaction()?;
    let id = field(a, "id")?;
    let epoch = &lib.epoch;
    let handoff = if cmd == "acknowledge" {
        one(
            &tx,
            "SELECT * FROM handoffs WHERE id=?",
            id,
            "handoff_not_found",
        )?
    } else {
        Value::Null
    };
    let lid = handoff["lease"].as_str().unwrap_or(id);
    let hash: Option<String> = tx
        .query_row("SELECT token_hash FROM leases WHERE id=?", [lid], |r| {
            r.get(0)
        })
        .optional()?;
    if !hash.is_some_and(|h| same_token(&h, &format!("{:x}", Sha256::digest(token.as_bytes())))) {
        return Err(fault("unauthorized", 4));
    }
    let l = view(&tx, epoch, lid)?;
    let result = match cmd {
        "lease" => l,
        "renew" => {
            if !matches!(l["state"].as_str(), Some("active" | "recovering")) {
                return Err(fault("lease_expired_or_fenced", 4));
            }
            let now = monotonic();
            let until = (now + 1800.).min(l["maximum_monotonic"].as_f64().unwrap_or(0.));
            if until <= now {
                return Err(fault("maximum_lease_reached", 4));
            }
            tx.execute(
                "UPDATE leases SET heartbeat=?,deadline=? WHERE id=?",
                params![now, until, lid],
            )?;
            audit(&tx, epoch, "lease_renewed", &l, None, json!({}))?;
            view(&tx, epoch, lid)?
        }
        "recover" => {
            if l["automatic_return"] == "close_connection_only; emulator_keeps_running" {
                return Err(fault("remote_emulator_recovery_unsupported", 5));
            }
            if !matches!(l["state"].as_str(), Some("active" | "recovering")) {
                return Err(fault("lease_expired_or_fenced", 4));
            }
            let kind = field(a, "kind")?;
            if !matches!(kind, "wake" | "close-system-anr") {
                return Err(fault("unsupported_recovery", 2));
            }
            if let Some(mut prior)=rows(&tx,"SELECT h.*,o.kind FROM handoffs h JOIN operations o ON o.id=h.operation WHERE h.lease=? AND h.state!='completed'",[lid])?.pop(){
                if prior["kind"]==kind && prior["epoch"]==*epoch && prior["fence"]==l["fence"]{prior.as_object_mut().unwrap().remove("kind");return Ok(prior)}
                let mut e=fault("handoff_already_pending",5);e.0["details"]=json!({"handoff_id":prior["id"],"operation_id":prior["operation"]});return Err(e)
            }
            let device = field(&l, "device")?;
            let recent:i64=tx.query_row("SELECT count(*) FROM operations WHERE device=? AND kind IN ('wake','close-system-anr') AND created>?",params![device,wall()-300.],|r|r.get(0))?;
            if recent >= 3 {
                quarantine(&tx, epoch, &l, "recovery_budget_exhausted")?;
                tx.commit()?;
                return Err(fault("recovery_budget_exhausted", 5));
            }
            let op = random_id(16)?;
            let hid = random_id(16)?;
            tx.execute(
                "INSERT INTO operations VALUES(?,?,?,?,'prepared',?,?,?,NULL,?)",
                params![
                    op,
                    device,
                    lid,
                    kind,
                    epoch,
                    l["fence"].as_i64(),
                    l["selector"].to_string(),
                    wall()
                ],
            )?;
            tx.execute(
                "INSERT INTO handoffs VALUES(?,?,?,?,?,'awaiting_pause',NULL,NULL,?)",
                params![hid, lid, op, l["fence"].as_i64(), epoch, wall()],
            )?;
            audit(
                &tx,
                epoch,
                "pause_requested",
                &l,
                Some(&op),
                json!({"handoff_id":hid,"test_interval":"interrupted/unknown if ANR"}),
            )?;
            one(
                &tx,
                "SELECT * FROM handoffs WHERE id=?",
                &hid,
                "handoff_not_found",
            )?
        }
        "return" if l["state"] == "closed" => l,
        "return" => {
            let device = field(&l, "device")?;
            let d = one(
                &tx,
                "SELECT * FROM devices WHERE id=?",
                device,
                "device_not_found",
            )?;
            let fence = d["fence"].as_i64();
            if tx.query_row("SELECT EXISTS(SELECT 1 FROM operations WHERE lease=? AND kind='auto-reclaim' AND state IN ('running','waiting'))",[lid],|r|r.get::<_,bool>(0))?{return Err(fault("auto_reclaim_in_progress",5))}
            let old=rows(&tx,"SELECT * FROM handoffs WHERE lease=? AND state!='completed' AND operation IN (SELECT id FROM operations WHERE kind='return')",[lid])?.into_iter().find(|h|h["epoch"]==*epoch && h["fence"]==d["fence"]);
            if let Some(h) = old {
                h
            } else {
                tx.execute("UPDATE operations SET state='cancelled' WHERE lease=? AND state='prepared' AND kind IN ('wake','close-system-anr')",[lid])?;
                tx.execute("UPDATE handoffs SET state='completed' WHERE lease=? AND operation IN (SELECT id FROM operations WHERE state='cancelled')",[lid])?;
                let reason = a["reason"].as_str().unwrap_or("borrower_return");
                let op = random_id(16)?;
                let hid = random_id(16)?;
                tx.execute(
                    "UPDATE leases SET state='returning',reason=? WHERE id=?",
                    params![reason, lid],
                )?;
                tx.execute("UPDATE devices SET state='returning' WHERE id=?", [device])?;
                tx.execute(
                    "INSERT INTO operations VALUES(?,?,?,'return','prepared',?,?,?,NULL,?)",
                    params![
                        op,
                        device,
                        lid,
                        epoch,
                        fence,
                        d["observation"].to_string(),
                        wall()
                    ],
                )?;
                tx.execute(
                    "INSERT INTO handoffs VALUES(?,?,?,?,?,'awaiting_stop',NULL,NULL,?)",
                    params![hid, lid, op, fence, epoch, wall()],
                )?;
                audit(
                    &tx,
                    epoch,
                    "stop_requested",
                    &l,
                    Some(&op),
                    json!({"handoff_id":hid,"reason":reason}),
                )?;
                one(
                    &tx,
                    "SELECT * FROM handoffs WHERE id=?",
                    &hid,
                    "handoff_not_found",
                )?
            }
        }
        "acknowledge" => {
            if handoff["state"] == "completed" {
                let saved: Option<String> = tx
                    .query_row(
                        "SELECT value FROM meta WHERE key='recovery_result:'||?",
                        [id],
                        |r| r.get(0),
                    )
                    .optional()?;
                let later=tx.query_row("SELECT EXISTS(SELECT 1 FROM handoffs WHERE lease=? AND rowid>(SELECT rowid FROM handoffs WHERE id=?))",params![lid,id],|r|r.get::<_,bool>(0))?;
                if let Some(ref saved) = saved {
                    if !later
                        && handoff["ack"] == a["state"]
                        && l["state"] == "active"
                        && handoff["fence"] == l["fence"]
                        && handoff["epoch"] == *epoch
                    {
                        return Ok(serde_json::from_str(saved)?);
                    }
                }
                let mut h = handoff;
                h["resume_permitted"] = json!(false);
                h["selector"] = json!({});
                h["reason"] = json!(if saved.is_some() {
                    "recovery_superseded"
                } else {
                    "historical_acknowledgement_only"
                });
                h
            } else {
                let d = one(
                    &tx,
                    "SELECT * FROM devices WHERE id=?",
                    field(&l, "device")?,
                    "device_not_found",
                )?;
                if handoff["epoch"] != *epoch || handoff["fence"] != d["fence"] {
                    return Err(fault("handoff_fenced", 4));
                }
                let op = one(
                    &tx,
                    "SELECT * FROM operations WHERE id=?",
                    field(&handoff, "operation")?,
                    "operation_not_found",
                )?;
                if op["kind"] != "return" {
                    if a["state"] != "paused" {
                        return Err(fault("acknowledgement_requires_paused", 2));
                    }
                    if l["state"] != "recovering" {
                        return Err(fault("lease_expired_or_fenced", 4));
                    }
                    let f = fixture.ok_or_else(|| fault("inventory_unknown", 5))?;
                    let obs = &f["devices"][field(&d, "id")?];
                    let opid = field(&op, "id")?;
                    let hardware_result = if host.is_some()
                        && obs["online"] == true
                        && obs["identity"] == d["observation"]["identity"]
                        && obs["transport"] == d["observation"]["transport"]
                    {
                        Some(crate::android::recover(&d, obs, field(&op, "kind")?))
                    } else {
                        None
                    };
                    let healthy = hardware_result.as_ref().is_none_or(|r| r.is_ok())
                        && f["complete"] != false
                        && (d["kind"] != "emulator" || f["capacity_trusted"] != false)
                        && f["fail_recover"] != true
                        && obs["online"] == true
                        && obs["identity"] == d["observation"]["identity"]
                        && obs["serial"] == d["observation"]["serial"]
                        && obs["transport"] == d["observation"]["transport"];
                    tx.execute("UPDATE handoffs SET ack='paused',source='borrower cooperative attestation',state='completed' WHERE id=?",[id])?;
                    if !healthy {
                        tx.execute("UPDATE operations SET state='unknown' WHERE id=?", [opid])?;
                        quarantine(&tx, epoch, &l, "recovery_failed")?;
                        tx.commit()?;
                        return Ok(json!({"state":"quarantined","resume_permitted":false}));
                    }
                    let result =
                        hardware_result.transpose()?.unwrap_or_else(||json!({"interrupted":op["kind"]=="close-system-anr","baseline":"retained"}));
                    let resp = json!({"state":"completed","resume_permitted":true,"operation_id":opid,"selector":obs,"result":result});
                    tx.execute(
                        "UPDATE operations SET state='completed',result=? WHERE id=?",
                        params![result.to_string(), opid],
                    )?;
                    tx.execute(
                        "INSERT OR REPLACE INTO meta VALUES(?,?)",
                        params![format!("recovery_result:{id}"), resp.to_string()],
                    )?;
                    audit(&tx, epoch, "resume_permitted", &l, Some(opid), result)?;
                    tx.commit()?;
                    return Ok(resp);
                }
                if a["state"] != "stopped" {
                    return Err(fault("acknowledgement_requires_stopped", 2));
                }
                let blocking=rows(&tx,"SELECT id,kind,state,epoch,fence,created FROM operations WHERE device=? AND id!=? AND state IN ('unknown','running','prepared') ORDER BY created",params![d["id"].as_str(),op["id"].as_str()])?;
                if !blocking.is_empty() {
                    tx.execute(
                        "UPDATE operations SET state='waiting' WHERE id=?",
                        [field(&op, "id")?],
                    )?;
                    tx.execute(
                        "UPDATE handoffs SET state='acknowledged',ack='stopped' WHERE id=?",
                        [id],
                    )?;
                    tx.commit()?;
                    return Ok(
                        json!({"state":"quarantined","reason":"old_coordinator_operations_need_attestation","blocking_operations":blocking,"remedy":"verify each old coordinator subprocess ended, then 'operation end OPERATION_ID --reason ...' or 'reconcile --device DEVICE --old-operations-ended'"}),
                    );
                }
                let f = fixture.ok_or_else(|| fault("inventory_unknown", 5))?;
                let obs = &f["devices"][field(&d, "id")?];
                if let Some(h) = host.as_mut() {
                    if d["kind"] == "remote-emulator" {
                        if !h.close_remote(&tx, lid) {
                            return Err(fault("remote_connection_unproven", 5));
                        }
                        tx.execute(
                            "UPDATE operations SET state='completed',result=? WHERE id=?",
                            params![
                                json!({"connection_closed":true,"emulator_stopped":false})
                                    .to_string(),
                                field(&op, "id")?
                            ],
                        )?;
                        tx.execute("UPDATE handoffs SET state='completed',ack='stopped',source='borrower cooperative attestation' WHERE id=?",[id])?;
                        close(&tx, epoch, &l, "remote_connection_closed")?;
                        let result = view(&tx, epoch, lid)?;
                        tx.commit()?;
                        return Ok(result);
                    } else if obs["online"] == true {
                        crate::android::ready(obs)?;
                    }
                }
                let online = obs["online"] == true;
                if f["complete"] == false
                    || (d["kind"] == "emulator" && f["capacity_trusted"] == false)
                    || !f["device_errors"][field(&d, "id")?].is_null()
                    || (online
                        && (f["unhealthy"] == true
                            || obs["identity"] != d["observation"]["identity"]))
                    || obs["booting"] == true
                    || (!online && d["kind"] == "physical")
                {
                    tx.execute(
                        "UPDATE operations SET state='unknown' WHERE id=?",
                        [field(&op, "id")?],
                    )?;
                    quarantine(&tx, epoch, &l, "return_unknown")?;
                    tx.commit()?;
                    return Ok(json!({"state":"quarantined","reason":"return_unknown"}));
                }
                if !online {
                    tx.execute("DELETE FROM claims WHERE device=?", [field(&d, "id")?])?;
                    tx.execute(
                        "DELETE FROM emulator_retention WHERE device=?",
                        [field(&d, "id")?],
                    )?;
                } else if d["kind"] == "emulator" {
                    tx.execute(
                        "INSERT OR REPLACE INTO emulator_retention VALUES(?,?)",
                        params![field(&d, "id")?, wall() + 1800.],
                    )?;
                }
                tx.execute(
                    "UPDATE operations SET state='completed' WHERE id=?",
                    [field(&op, "id")?],
                )?;
                tx.execute("UPDATE handoffs SET ack='stopped',source='borrower cooperative attestation',state='completed' WHERE id=?",[id])?;
                close(&tx, epoch, &l, "borrower_return")?;
                view(&tx, epoch, lid)?
            }
        }
        _ => return Err(fault("unknown_command", 2)),
    };
    tx.commit()?;
    Ok(result)
}
pub fn end_operation(lib: &mut Ledger, a: &Value) -> Result<Value> {
    let reason = a["reason"]
        .as_str()
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| fault("operation_end_reason_required", 2))?;
    let stopped = a["stopped"] == true;
    let id = field(a, "id")?;
    let tx = lib.db.transaction()?;
    let row = one(
        &tx,
        "SELECT * FROM operations WHERE id=?",
        id,
        "operation_not_found",
    )?;
    let state = field(&row, "state")?;
    if state == "operator_verified_ended" {
        return Ok(row);
    }
    let fence: Option<i64> = tx
        .query_row(
            "SELECT fence FROM devices WHERE id=?",
            [row["device"].as_str()],
            |r| r.get(0),
        )
        .optional()?;
    let stale = fence.is_none_or(|f| row["fence"].as_i64().is_some_and(|n| n < f))
        || row["epoch"] != lib.epoch;
    let refusal = match state {
        "cancelled" | "completed" | "failed" => Some("operation_already_terminal"),
        "running" if !stopped => Some("running_operation_requires_old_client_stopped"),
        "prepared" | "waiting" if !stale && !stopped => {
            Some("current_fence_operation_requires_old_client_stopped")
        }
        _ => None,
    };
    if let Some(msg) = refusal {
        let mut e = fault(msg, 5);
        e.0["details"] = json!({"operation_id":id,"state":state});
        if msg.starts_with("current_fence") {
            e.0["details"]["fence"] = row["fence"].clone();
        }
        return Err(e);
    }
    let mut result = json!({"operator_attested_ended":true,"reason":reason,"previous_state":state,"old_client_stopped":stopped});
    tx.execute(
        "UPDATE operations SET state='operator_verified_ended',result=? WHERE id=?",
        params![result.to_string(), id],
    )?;
    tx.execute(
        "UPDATE handoffs SET state='completed' WHERE operation=? AND state!='completed'",
        [id],
    )?;
    result["actor"] = json!({"uid":unsafe{libc::getuid()},"role":"operator"});
    audit(
        &tx,
        &lib.epoch,
        "operator_operation_ended",
        &json!({"id":row["lease"],"device":row["device"]}),
        Some(id),
        result,
    )?;
    let result = one(
        &tx,
        "SELECT * FROM operations WHERE id=?",
        id,
        "operation_not_found",
    )?;
    tx.commit()?;
    Ok(result)
}

fn quarantine(db: &Connection, epoch: &str, l: &Value, reason: &str) -> Result<()> {
    db.execute(
        "UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?",
        [field(l, "device")?],
    )?;
    db.execute(
        "UPDATE leases SET state='revoked',reason=? WHERE id=?",
        params![reason, field(l, "id")?],
    )?;
    audit(
        db,
        epoch,
        "device_quarantined",
        l,
        None,
        json!({"reason":reason}),
    )
}

#[cfg(test)]
mod menu_status_tests {
    use super::*;

    #[test]
    fn summary_matches_visible_quarantine_and_lease_attention() {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(
            "CREATE TABLE devices(id,state,fence);
            CREATE TABLE leases(device,state,epoch,fence,deadline);
            INSERT INTO devices VALUES('a','available',1),('b','retired',1);
            INSERT INTO leases VALUES('a','active','epoch',1,1e30),('b','revoked','old',0,0);",
        )
        .unwrap();
        let attention = || has_menu_attention(&db, "epoch").unwrap();
        assert!(!attention());
        for change in ["deadline=0", "epoch='old'", "fence=0", "state='revoked'"] {
            db.execute(&format!("UPDATE leases SET {change} WHERE device='a'"), [])
                .unwrap();
            assert!(attention(), "{change}");
            db.execute("UPDATE leases SET deadline=1e30,epoch='epoch',fence=1,state='active' WHERE device='a'", []).unwrap();
        }
        db.execute("UPDATE leases SET state='closed',deadline=0", [])
            .unwrap();
        assert!(!attention());
        db.execute("UPDATE devices SET state='quarantined' WHERE id='a'", [])
            .unwrap();
        assert!(attention());
    }
}
