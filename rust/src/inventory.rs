use crate::{
    ledger::{event, rows},
    runtime::*,
    service::{field, Service},
};
use rusqlite::{params, Connection};
use serde_json::{json, Value};
use std::{fs, path::Path};
fn device(db: &Connection, id: &str) -> Result<Value> {
    rows(db, "SELECT * FROM devices WHERE id=?", [id])?
        .pop()
        .ok_or_else(|| fault("device_not_found", 2))
}
fn validate(kind: &str, alias: &str, spec: &mut Value) -> Result<()> {
    if !spec.is_object() {
        return Err(fault("spec_must_be_object", 2));
    }
    if kind == "remote-emulator" && !alias.trim().is_empty() {
        return crate::remote::validate(spec);
    }
    if !matches!(kind, "physical" | "emulator") || alias.trim().is_empty() {
        return Err(fault("invalid_registration", 2));
    }
    let required: &[&str] = if kind == "physical" {
        &["hardware_serial", "model", "serials"]
    } else {
        &["avd_name", "avd_path", "avd_identity", "sdk_root"]
    };
    for k in required {
        if spec[k].is_null() || spec[k] == "" {
            return Err(fault("incomplete_identity", 2));
        }
        if *k != "serials" && spec[k].as_str().is_none_or(|s| s.trim().is_empty()) {
            return Err(fault("identity_fields_must_be_nonempty_strings", 2));
        }
    }
    if kind == "physical"
        && spec["serials"].as_array().is_none_or(|v| {
            v.is_empty()
                || v.iter().any(|s| {
                    s.as_str()
                        .is_none_or(|s| s.trim().is_empty() || s.starts_with('-'))
                })
        })
    {
        return Err(fault("serials_must_be_nonempty_string_array", 2));
    }
    if spec.get("capabilities").is_some_and(|v| {
        v.as_object().is_none_or(|m| {
            m.iter()
                .any(|(k, v)| k.trim().is_empty() || v.is_object() || v.is_array() || v.is_null())
        })
    }) {
        return Err(fault("capabilities_must_be_scalar_object", 2));
    }
    if spec
        .get("lock_policy")
        .is_some_and(|v| v != "no-credential-wake")
    {
        return Err(fault("unsupported_lock_policy", 2));
    }
    if kind == "emulator" {
        if spec["avd_name"].as_str().unwrap().starts_with('-') {
            return Err(fault("invalid_avd_name", 2));
        }
        if spec.get("gpu").is_some_and(|v| {
            v.as_str()
                .is_none_or(|s| s.trim().is_empty() || s.starts_with('-'))
        }) {
            return Err(fault("invalid_gpu_mode", 2));
        }
        if spec["avd_identity"].as_str().unwrap().starts_with("v2:") {
            let p = Path::new(spec["avd_path"].as_str().unwrap());
            if !p.is_absolute() {
                return Err(fault("v2 AVD registration path must be absolute", 5));
            }
            spec["avd_path"] = json!(fs::canonicalize(p).map_err(|_| fault(
                "invalid_registration: AVD storage path missing or unreadable",
                5
            ))?);
        }
    }
    Ok(())
}
fn overlap(a: &Value, b: &Value) -> bool {
    a.as_array().is_some_and(|x| {
        b.as_array()
            .is_some_and(|y| x.iter().any(|t| y.contains(t)))
    })
}
pub fn dispatch(service: &mut Service, cmd: &str, a: &Value) -> Result<Value> {
    let snapshot = if cmd == "delete" {
        Some(service.snapshot()?)
    } else {
        None
    };
    let lib = &mut service.lib;
    let tx = lib.db.transaction()?;
    let result = match cmd {
        "devices" => {
            let mut devices=rows(&tx,"SELECT d.*, (SELECT json_extract(r.body,'$.task') FROM leases l JOIN requests r ON r.id=l.request WHERE l.device=d.id AND l.state!='closed') AS task FROM devices d ORDER BY alias,id",[])?;
            for d in &mut devices {
                if d["task"].as_str().unwrap_or("").is_empty() {
                    d.as_object_mut().unwrap().remove("task");
                }
                d["attention"] = crate::leases::attention(&tx, &lib.epoch, field(d, "id")?)?;
            }
            let claims=rows(&tx,"SELECT c.*,coalesce((SELECT json_extract(r.body,'$.task') FROM leases l JOIN requests r ON r.id=l.request WHERE l.device=c.device AND l.state!='closed'),'') AS task FROM claims c ORDER BY key",[])?;
            json!({"devices":devices,"claims":claims,"inventory_complete":service.observation["complete"]})
        }
        "register" => {
            let (kind, alias) = (field(a, "kind")?, field(a, "alias")?);
            let mut spec = a["spec"].clone();
            validate(kind, alias, &mut spec)?;
            if service.host.is_some() && kind == "emulator" {
                crate::android::verify_avd(&spec)?;
            }
            let id = random_id(16)?;
            if kind == "remote-emulator" {
                if service.host.is_none() {
                    return Err(fault("remote_channel_unavailable", 5));
                }
                crate::remote::probe(
                    &json!({"id":id,"spec":spec}),
                    &lib.dir,
                    &service.host.as_ref().unwrap().peers,
                )?;
            }
            for d in rows(
                &tx,
                "SELECT spec FROM devices WHERE state!='retired' AND kind=?",
                [kind],
            )? {
                let key = if kind == "physical" {
                    "hardware_serial"
                } else {
                    "avd_path"
                };
                if (kind == "remote-emulator"
                    && d["spec"]["host_identity"] == spec["host_identity"]
                    && d["spec"]["avd_identity"] == spec["avd_identity"])
                    || (kind != "remote-emulator" && d["spec"][key] == spec[key])
                {
                    return Err(fault("identity_already_registered", 2));
                }
                if kind == "physical" && overlap(&d["spec"]["serials"], &spec["serials"]) {
                    return Err(fault("transport_alias_already_registered", 2));
                }
            }

            tx.execute(
                "INSERT INTO devices(id,kind,alias,spec) VALUES(?,?,?,?)",
                params![id, kind, alias, spec.to_string()],
            )?;
            event(
                &tx,
                &lib.epoch,
                "device_registered",
                Some(&id),
                None,
                json!({"kind":kind,"alias":alias,"baseline":"retained; not certified clean"}),
            )?;
            device(&tx, &id)?
        }
        "retire" => {
            let id = field(a, "id")?;
            let d = device(&tx, id)?;
            if a["reason"].as_str().is_none_or(|s| s.trim().is_empty()) {
                return Err(fault("retirement_reason_required", 2));
            }
            if a["stopped"] != true {
                return Err(fault("retirement_requires_old_client_stopped", 5));
            }
            for (query,msg) in [("SELECT EXISTS(SELECT 1 FROM leases WHERE device=? AND state!='closed')","retirement_refused_occupied"),("SELECT EXISTS(SELECT 1 FROM operations WHERE device=? AND state IN ('prepared','running','unknown','waiting'))","retirement_refused_unresolved_operation")]{
                if tx.query_row(query,[id],|r|r.get::<_,bool>(0))?{return Err(fault(msg,5))}
            }
            if d["state"] != "retired" {
                tx.execute(
                    "UPDATE devices SET state='retired',fence=fence+1,version=version+1 WHERE id=?",
                    [id],
                )?;
                tx.execute("DELETE FROM emulator_retention WHERE device=?", [id])?;
                tx.execute("UPDATE claims SET device=NULL,state=CASE WHEN state='live' THEN 'foreign' ELSE state END WHERE device=?",[id])?;
                event(
                    &tx,
                    &lib.epoch,
                    "device_retired",
                    Some(id),
                    None,
                    json!({"reason":a["reason"],"old_client_stopped":true,"device_action":"none; metadata only"}),
                )?;
            }
            device(&tx, id)?
        }
        "delete" => {
            let id = field(a, "id")?;
            let d = device(&tx, id)?;
            if d["state"] != "retired" {
                return Err(fault("deletion_requires_retired", 5));
            }
            for(query,msg)in [
                ("SELECT EXISTS(SELECT 1 FROM leases WHERE device=?1 AND state IS NOT 'closed')","deletion_refused_unclosed_lease"),
                ("SELECT EXISTS(SELECT 1 FROM claims WHERE device=?1)","deletion_refused_claim"),
                ("SELECT EXISTS(SELECT 1 FROM requests WHERE (json_extract(body,'$.device')=?1 OR id IN (SELECT request FROM leases WHERE device=?1)) AND coalesce(state,'') NOT IN ('closed','cancelled','timed_out','expired'))","deletion_refused_pending_request"),
                ("SELECT EXISTS(SELECT 1 FROM operations WHERE (device=?1 OR lease IN (SELECT id FROM leases WHERE device=?1)) AND coalesce(state,'') NOT IN ('completed','cancelled','operator_verified_ended'))","deletion_refused_unresolved_operation"),
                ("SELECT EXISTS(SELECT 1 FROM handoffs WHERE state IS NOT 'completed' AND (lease IN (SELECT id FROM leases WHERE device=?1) OR operation IN (SELECT id FROM operations WHERE device=?1)))","deletion_refused_pending_handoff")
            ]{if tx.query_row(query,[id],|r|r.get::<_,bool>(0))?{return Err(fault(msg,5))}}
            let fixture = snapshot.unwrap();
            let mut serials = d["spec"]["serials"].as_array().cloned().unwrap_or_default();
            for other in rows(
                &tx,
                "SELECT * FROM devices WHERE kind=?",
                [field(&d, "kind")?],
            )? {
                let spec = &other["spec"];
                let related = if d["kind"] == "physical" {
                    spec["hardware_serial"] == d["spec"]["hardware_serial"]
                        || overlap(&spec["serials"], &d["spec"]["serials"])
                } else {
                    ["avd_name", "avd_path", "avd_identity"]
                        .iter()
                        .any(|k| spec[k] == d["spec"][k])
                };
                if related {
                    for obs in [
                        &other["observation"],
                        &fixture["devices"][field(&other, "id")?],
                    ] {
                        if obs["online"] == true {
                            return Err(fault("deletion_refused_observed_online", 5));
                        }
                        if obs["serial"].is_string() {
                            serials.push(obs["serial"].clone());
                        }
                    }
                }
            }
            if fixture["instances"].as_array().is_some_and(|arr| {
                arr.iter().any(|i| {
                    i["device_id"] == id
                        || serials.contains(&i["serial"])
                        || (d["kind"] == "emulator" && i["avd"] == d["spec"]["avd_name"])
                })
            }) || rows(&tx, "SELECT key FROM claims", [])?
                .iter()
                .any(|c| serials.contains(&c["key"]))
            {
                return Err(fault("deletion_refused_observed_online", 5));
            }
            tx.execute(
                "INSERT INTO meta SELECT 'lease_device:'||id,device FROM leases WHERE device=?",
                [id],
            )?;
            tx.execute("UPDATE leases SET device=NULL WHERE device=?", [id])?;
            event(
                &tx,
                &lib.epoch,
                "device_deleted",
                Some(id),
                None,
                json!({"registration":d,"actor":{"uid":unsafe{libc::getuid()},"role":"operator"},"device_action":"none; metadata only"}),
            )?;
            tx.execute("DELETE FROM devices WHERE id=?", [id])?;
            json!({"state":"deleted","id":id})
        }
        _ => return Err(fault("unknown_command", 2)),
    };
    tx.commit()?;
    Ok(result)
}
