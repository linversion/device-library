//! Sandbox-only adapter. All simulated device activity is recorded in the fixture.
use crate::{
    leases,
    ledger::{event, monotonic, rows, wall, Ledger},
    owner,
    runtime::*,
    service::field,
};
use rusqlite::params;
use serde_json::{json, Value};
use std::{fs, path::Path};
fn change(f: &mut Value, d: &Value, on: bool) -> Result<Value> {
    let id = field(d, "id")?;
    let serial = format!("emulator-{}", id.chars().take(6).collect::<String>());
    let obs =
        json!({"online":on,"serial":serial,"transport":"1","identity":d["spec"]["avd_identity"]});
    let mut instances = f["instances"].as_array().cloned().unwrap_or_default();
    instances.retain(|i| i["device_id"] != id);
    if on {
        instances.push(json!({"key":serial,"serial":serial,"device_id":id}))
    }
    f["instances"] = json!(instances);
    f["devices"][id] = obs.clone();
    Ok(obs)
}
fn save(path: &Path, f: &Value) -> Result<()> {
    let tmp = path.with_extension(format!("{}.tmp", random_id(8)?));
    private_file(&tmp, &serde_json::to_vec(f)?)?;
    fs::rename(tmp, path)?;
    Ok(())
}
pub fn tick(lib: &mut Ledger, path: &Path) -> Result<Value> {
    let mut f: Value = serde_json::from_slice(&fs::read(path)?)?;
    let complete = f["complete"] != false;
    let trusted = complete && f["capacity_trusted"] != false;
    let tx = lib.db.transaction()?;
    let epoch = &lib.epoch;
    let now = monotonic();
    for r in rows(
        &tx,
        "SELECT id FROM requests WHERE state='queued' AND deadline<=?",
        [now],
    )? {
        let id = field(&r, "id")?;
        tx.execute("UPDATE requests SET state='timed_out' WHERE id=?", [id])?;
        event(&tx, epoch, "request_timed_out", None, Some(id), json!({}))?;
    }
    for l in rows(&tx,"SELECT l.*,m.value AS owner,d.kind,d.spec FROM leases l JOIN devices d ON d.id=l.device LEFT JOIN meta m ON m.key='request_owner:'||l.request WHERE l.state='active'",[])?{
        let owner:Value=serde_json::from_str(l["owner"].as_str().unwrap_or("null"))?;
        let status=if owner.is_null(){owner::State::Alive}else{owner::state(&owner)};
        if status!=owner::State::Alive||l["deadline"].as_f64().is_some_and(|t|t<=now){
            let device=field(&l,"device")?;let reason=match status{owner::State::Unknown=>"borrower_process_unknown",owner::State::Exited=>"borrower_process_exited",owner::State::Alive=>"lease_expired"};
            let pending=tx.query_row("SELECT EXISTS(SELECT 1 FROM operations WHERE device=? AND state IN ('unknown','running','waiting','prepared'))",[device],|r|r.get::<_,bool>(0))?;
            if !pending && status!=owner::State::Unknown && l["kind"]=="emulator" && trusted&&f["fail_stop"]!=true&&f["devices"][device]["identity"]==l["spec"]["avd_identity"]{
                let obs=change(&mut f,&json!({"id":device,"spec":l["spec"]}),false)?;
                save(path,&f)?;tx.execute("UPDATE devices SET observation=? WHERE id=?",params![obs.to_string(),device])?;
                tx.execute("DELETE FROM claims WHERE device=?",[device])?;leases::close(&tx,epoch,&l,reason)?;
            }else{
                tx.execute("UPDATE leases SET state='revoked',reason=? WHERE id=?",params![reason,l["id"].as_str()])?;
                tx.execute("UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?",[device])?;
            }
        }
    }
    for r in rows(&tx,"SELECT r.id,m.value AS owner FROM requests r JOIN meta m ON m.key='request_owner:'||r.id WHERE r.state='queued'",[])?{
        let saved:Value=serde_json::from_str(field(&r,"owner")?)?;
        let status=owner::state(&saved);
        if status!=owner::State::Alive{
            let id=field(&r,"id")?;
            tx.execute("UPDATE requests SET state='cancelled' WHERE id=?",[id])?;
            event(&tx,epoch,if status==owner::State::Unknown{"borrower_process_unknown"}else{"borrower_process_exited"},None,Some(id),json!({}))?;
        }
    }
    let devices=rows(&tx,"SELECT * FROM devices WHERE state NOT IN ('retired','quarantined','loaned','returning','preparing') ORDER BY alias,id",[])?;
    for d in devices {
        let id = field(&d, "id")?;
        let mut obs = f["devices"][id].clone();
        if obs.is_null() {
            obs = json!({"online":false});
        }
        let ready = complete && f["device_errors"][id].is_null() && obs["trusted"] != false;
        let state = if !ready {
            "offline"
        } else if d["kind"] == "physical" {
            if obs["online"] == true
                && obs["identity"] == d["spec"]["hardware_serial"]
                && d["spec"]["serials"]
                    .as_array()
                    .is_some_and(|s| s.contains(&obs["serial"]))
            {
                "available"
            } else {
                "offline"
            }
        } else if d["kind"] == "emulator" && trusted {
            if obs["online"] == true
                && !tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM claims WHERE device=? AND state='live')",
                    [id],
                    |r| r.get::<_, bool>(0),
                )?
            {
                "quarantined"
            } else {
                "available"
            }
        } else {
            "offline"
        };
        if d["observation"] != obs || d["state"] != state {
            tx.execute(
                "UPDATE devices SET state=?,observation=?,observed=?,version=version+1 WHERE id=?",
                params![state, obs.to_string(), wall(), id],
            )?;
        }
    }
    for r in rows(
        &tx,
        "SELECT * FROM requests WHERE state='queued' ORDER BY seq",
        [],
    )? {
        let body = &r["body"];
        for d in rows(&tx,"SELECT * FROM devices WHERE state='available' AND NOT EXISTS (SELECT 1 FROM leases WHERE device=devices.id AND state!='closed') ORDER BY alias,id",[])?{
            let id=field(&d,"id")?;
            if (!body["device"].is_null() && body["device"]!=id)||(body["kind"]!="any"&&body["kind"]!=d["kind"]) || (!trusted&&d["kind"]=="emulator")||!complete ||f["unhealthy"]==true{continue}
            if body["requires"].as_object().is_some_and(|m|m.iter().any(|(k,v)|{let cap=&d["spec"]["capabilities"][k];cap!=v&&cap.to_string()!=v.as_str().unwrap_or("")})){continue}
            let rid=field(&r,"id")?;
            let owner_json:String=tx.query_row("SELECT value FROM meta WHERE key='request_owner:'||?",[rid],|row|row.get(0))?;
            let parent:Value=serde_json::from_str(&owner_json)?;
            if parent["pid"].as_i64().and_then(|n|i32::try_from(n).ok()).and_then(owner::identity).is_none_or(|s|parent["identity"]!=s){continue}
            let mut obs=d["observation"].clone();
            if d["kind"]=="emulator" && obs["online"]!=true{
                let used=f["instances"].as_array().map_or(0,Vec::len) as i64;
                let claims:i64=tx.query_row("SELECT count(*) FROM claims",[],|r|r.get(0))?;
                if used.max(claims)>=lib.capacity||f["fail_start"]==true{continue}
                obs=change(&mut f,&d,true)?;save(path,&f)?;
                tx.execute("INSERT INTO claims VALUES(?,?,'live',NULL)",params![obs["serial"].as_str(),id])?;
            }
            if obs["online"]!=true{continue}
            let lid=random_id(16)?;let op=random_id(16)?;let fence=d["fence"].as_i64().unwrap_or(0)+1;
            let prep=json!({"healthy":true,"recoveries":[]});let now=monotonic();
            tx.execute("INSERT INTO leases SELECT ?,?,?,?,?,value,?,?,'active',?,?,?,?,NULL,NULL FROM meta WHERE key='request_auth:'||?",params![lid,rid,id,r["borrower"].as_str(),r["session"].as_str(),fence,epoch,now,now,now+1800.,now+7200.,rid])?;
            tx.execute("UPDATE requests SET state='active' WHERE id=?",[rid])?;
            tx.execute("UPDATE devices SET state='loaned',observation=?,observed=?,fence=? WHERE id=?",params![obs.to_string(),wall(),fence,id])?;
            tx.execute("DELETE FROM emulator_retention WHERE device=?",[id])?;
            tx.execute("INSERT INTO operations VALUES(?,?,?,'prepare','completed',?,?,?,?,?)",params![op,id,lid,epoch,fence,obs.to_string(),prep.to_string(),wall()])?;
            tx.execute("INSERT INTO events(at,epoch,type,device,lease,request,operation,payload) VALUES(?,?,'lease_active',?,?,?,?,?)",params![wall(),epoch,id,lid,rid,op,json!({"selector":obs,"preparation":prep,"baseline":"retained; not clean-certified"}).to_string()])?;
            break
        }
    }
    for d in rows(&tx,"SELECT d.* FROM emulator_retention e JOIN devices d ON e.device=d.id WHERE e.expires_at<=? AND d.state='available' AND d.kind='emulator' AND NOT EXISTS(SELECT 1 FROM leases l WHERE l.device=d.id AND l.state!='closed')",[wall()])?{
        let id=field(&d,"id")?;
        let pending=tx.query_row("SELECT EXISTS(SELECT 1 FROM operations WHERE device=? AND state IN ('unknown','prepared','running','waiting'))",[id],|r|r.get::<_,bool>(0))?;
        if pending || !trusted || f["fail_stop"]==true || f["devices"][id]["identity"]!=d["spec"]["avd_identity"]{
            tx.execute("UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?",[id])?;
            tx.execute("UPDATE claims SET state='uncertain' WHERE device=?",[id])?;
            event(&tx,epoch,"emulator_retention_blocked",Some(id),None,json!({"occupancy_retained":true}))?;
        }else{
            let obs=change(&mut f,&d,false)?;save(path,&f)?;
            tx.execute("DELETE FROM claims WHERE device=?",[id])?;
            tx.execute("UPDATE devices SET observation=?,fence=fence+1,observed=? WHERE id=?",params![obs.to_string(),wall(),id])?;
            tx.execute("DELETE FROM emulator_retention WHERE device=?",[id])?;
            event(&tx,epoch,"emulator_retention_expired",Some(id),None,json!({}))?;
        }
    }
    tx.commit()?;
    Ok(
        json!({"complete":trusted&&f["device_errors"].as_object().is_none_or(|o|o.is_empty()),"capacity_trusted":trusted,"device_errors":f["device_errors"]}),
    )
}

pub fn reconcile(lib: &mut Ledger, path: &Path, a: &Value) -> Result<Value> {
    let id = field(a, "device")?;
    let reason = a["reason"]
        .as_str()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| fault("reconciliation_reason_required", 2))?;
    let original = rows(&lib.db, "SELECT * FROM devices WHERE id=?", [id])?
        .pop()
        .ok_or_else(|| fault("device_not_found", 2))?;
    if original["state"] == "retired" {
        return Err(fault("retired_registration_requires_new_device_id", 5));
    }
    if lib.db.query_row("SELECT EXISTS(SELECT 1 FROM operations WHERE device=? AND (state='running' OR (kind='auto-reclaim' AND state='waiting')))",[id],|r|r.get::<_,bool>(0))?{return Err(fault("device_operation_in_progress",5))}
    let report = tick(lib, path)?;
    if report["complete"] != true {
        return Ok(report);
    }
    let stopped = a["stopped"] == true;
    let f: Value = serde_json::from_slice(&fs::read(path)?)?;
    let tx = lib.db.transaction()?;
    let d = rows(&tx, "SELECT * FROM devices WHERE id=?", [id])?
        .pop()
        .ok_or_else(|| fault("device_not_found", 2))?;
    if a["operations_ended"] == true {
        let n=tx.execute("UPDATE operations SET state='operator_verified_ended' WHERE device=? AND (state='unknown' OR (state IN ('prepared','waiting') AND fence<?))",params![id,d["fence"].as_i64()])?;
        event(
            &tx,
            &lib.epoch,
            "operator_operations_ended",
            Some(id),
            None,
            json!({"reason":reason,"source":"operator attestation","operations_ended":n}),
        )?;
    }
    let lease = rows(
        &tx,
        "SELECT * FROM leases WHERE device=? AND state!='closed'",
        [id],
    )?
    .pop();
    let pending=tx.query_row("SELECT EXISTS(SELECT 1 FROM operations WHERE device=? AND state IN ('unknown','prepared','running','waiting'))",[id],|r|r.get::<_,bool>(0))?;
    if pending || (lease.is_some() && !stopped) || (d["state"] == "quarantined" && !stopped) {
        tx.commit()?;
        return Ok(json!({"state":d["state"],"occupancy_retained":lease.is_some()}));
    }
    let obs = &f["devices"][id];
    let online = obs["online"] == true;
    let matched = if d["kind"] == "emulator" {
        obs["identity"] == d["spec"]["avd_identity"]
    } else {
        obs["identity"] == d["spec"]["hardware_serial"]
            && d["spec"]["serials"]
                .as_array()
                .is_some_and(|v| v.contains(&obs["serial"]))
    };
    if obs["booting"] == true
        || obs["trusted"] == false
        || (online && (!matched || f["unhealthy"] == true))
        || (!online && lease.is_some() && d["kind"] == "physical")
    {
        return Err(fault("reconciliation_observation_untrusted", 5));
    }
    if let Some(l) = lease {
        let op = random_id(16)?;
        let hid = random_id(16)?;
        let lid = field(&l, "id")?;
        tx.execute("UPDATE handoffs SET state='completed' WHERE lease=?", [lid])?;
        tx.execute(
            "INSERT INTO operations VALUES(?,?,?,'return','completed',?,?,?,? ,?)",
            params![
                op,
                id,
                lid,
                lib.epoch,
                d["fence"].as_i64(),
                obs.to_string(),
                json!({"baseline":"retained; borrower changes unobserved"}).to_string(),
                wall()
            ],
        )?;
        tx.execute(
            "INSERT INTO handoffs VALUES(?,?,?,?,?,'completed','stopped','operator attestation',?)",
            params![hid, lid, op, d["fence"].as_i64(), lib.epoch, wall()],
        )?;
        leases::audit(
            &tx,
            &lib.epoch,
            "operator_stopped_attestation",
            &l,
            Some(&op),
            json!({"reason":reason}),
        )?;
        leases::close(&tx, &lib.epoch, &l, reason)?;
        let out = leases::view(&tx, &lib.epoch, lid)?;
        tx.commit()?;
        return Ok(out);
    }
    let state = if online || d["kind"] == "emulator" {
        "available"
    } else {
        "offline"
    };
    tx.execute(
        "UPDATE devices SET state=?,observation=?,observed=? WHERE id=?",
        params![
            state,
            if obs.is_null() {
                json!({"online":false})
            } else {
                obs.clone()
            }
            .to_string(),
            wall(),
            id
        ],
    )?;
    if stopped {
        tx.execute(
            "UPDATE claims SET state='live' WHERE device=? AND state='foreign'",
            [id],
        )?;
    }
    event(
        &tx,
        &lib.epoch,
        "operator_reconciled",
        Some(id),
        None,
        json!({"reason":reason,"old_client_stopped":stopped}),
    )?;
    tx.commit()?;
    Ok(json!({"state":state,"occupancy_retained":false}))
}
