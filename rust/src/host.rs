//! Native coordinator control and preparation for registered Android devices.
use crate::{
    android, leases,
    ledger::{event, monotonic, rows, wall},
    owner, remote,
    runtime::*,
    service::{field, Service},
};
use rusqlite::{params, Connection};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    path::Path,
    sync::{Arc, Mutex, MutexGuard},
    thread,
    time::{Duration, Instant},
};
pub type Shared = Arc<Mutex<Service>>;
pub struct Host {
    pub peers: Arc<remote::PeerPool>,
    channels: HashMap<String, remote::Channel>,
    pub inventory: Value,
    clock: (f64, f64),
    stable_passes: HashMap<String, u8>,
}
impl Host {
    pub fn new() -> Self {
        Self {
            peers: Arc::default(),
            channels: HashMap::new(),
            inventory: json!({"complete":false,"devices":{},"capacity_trusted":false}),
            clock: (monotonic(), wall()),
            stable_passes: HashMap::new(),
        }
    }
    pub fn close_remote(&mut self, db: &Connection, id: &str) -> bool {
        if !self.channels.contains_key(id) {
            let saved = db.query_row(
                "SELECT value FROM meta WHERE key='remote_selector:'||?",
                [id],
                |r| r.get::<_, String>(0),
            );
            return saved
                .ok()
                .and_then(|v| serde_json::from_str(&v).ok())
                .is_some_and(|v| remote::endpoints_closed(&v));
        }
        if self.channels.get_mut(id).is_some_and(|c| c.close()) {
            self.channels.remove(id);
            true
        } else {
            false
        }
    }
}
fn lock(s: &Shared) -> Result<MutexGuard<'_, Service>> {
    s.lock()
        .map_err(|_| fault("coordinator_state_unavailable", 6))
}
fn list(db: &Connection) -> Result<Vec<Value>> {
    rows(
        db,
        "SELECT * FROM devices WHERE state!='retired' ORDER BY alias,id",
        [],
    )
}
fn snapshot(devices: &[Value], root: &Path, peers: &remote::PeerPool) -> Result<Value> {
    peers.retain(devices);
    let mut f=android::observe(devices).unwrap_or_else(|e|json!({"complete":false,"capacity_trusted":false,"instances":[],"devices":{},"device_errors":{},"reason":e.0["reason"]}));
    for d in devices.iter().filter(|d| d["kind"] == "remote-emulator") {
        let id = field(d, "id")?;
        match remote::probe(d, root, peers) {
            Ok(obs) => f["devices"][id] = obs,
            Err(e) => {
                f["device_errors"][id] = e.0["reason"].clone();
                f["devices"][id] = json!({"trusted":false,"reason":e.0["reason"]});
            }
        }
    }
    Ok(f)
}
pub fn control(s: Shared) {
    loop {
        if s.lock().map_or(true, |x| x.stopping) {
            break;
        }
        if let Err(e) = cycle(&s) {
            if let Ok(mut g) = s.lock() {
                g.observation =
                    json!({"complete":false,"capacity_trusted":false,"reason":e.0["reason"]});
            }
        }
        thread::sleep(Duration::from_millis(500));
    }
}
fn cycle(s: &Shared) -> Result<()> {
    let (devices, root, peers) = {
        let g = lock(s)?;
        (
            list(&g.lib.db)?,
            g.lib.dir.clone(),
            g.host.as_ref().unwrap().peers.clone(),
        )
    };
    let f = snapshot(&devices, &root, &peers)?;
    let mut g = lock(s)?;
    if g.stopping {
        return Ok(());
    }
    let Service {
        lib,
        host,
        observation,
        ..
    } = &mut *g;
    let host = host.as_mut().unwrap();
    let clock = (monotonic(), wall());
    let delta = (clock.1 - host.clock.1) - (clock.0 - host.clock.0);
    host.clock = clock;
    let tx = lib.db.transaction()?;
    let epoch = &lib.epoch;
    if delta.abs() > 5. {
        tx.execute_batch("UPDATE devices SET state='quarantined',fence=fence+1 WHERE id IN(SELECT device FROM leases WHERE state='active');UPDATE leases SET state='revoked',reason='clock_or_sleep_uncertain' WHERE state='active';")?;
        tx.execute(
            "UPDATE emulator_retention SET expires_at=expires_at+?",
            [delta],
        )?;
        event(&tx, epoch, "clock_discontinuity", None, None, json!({}))?;
    }
    let trusted = f["capacity_trusted"] == true;
    let mut stop_jobs = Vec::new();
    for lease in rows(&tx,"SELECT * FROM leases l WHERE l.state='revoked' AND l.reason IN ('connection_changed','observation_untrusted') AND NOT EXISTS(SELECT 1 FROM operations o WHERE (o.device=l.device OR o.lease=l.id) AND o.state IN ('prepared','running','waiting','unknown'))",[])?{
        let lid=field(&lease,"id")?;
        tx.execute("UPDATE leases SET state='closed',reason='revoked_settled',closed_at=? WHERE id=?",params![wall(),lid])?;
        tx.execute("UPDATE requests SET state='closed' WHERE id=? AND state NOT IN ('failed','expired','timed_out','cancelled')",[lease["request"].as_str()])?;
        leases::audit(&tx,epoch,"revoked_lease_settled",&lease,None,json!({"previous_reason":lease["reason"]}))?;
    }
    for prior in &devices {
        let id = field(prior, "id")?;
        let obs = &f["devices"][id];
        let current = rows(&tx, "SELECT * FROM devices WHERE id=?", [id])?.pop();
        let Some(d) = current else { continue };
        if d["state"] != prior["state"] || d["fence"] != prior["fence"] || d["state"] == "retired" {
            continue;
        }
        let ok = obs.is_object() && obs["trusted"] != false && f["device_errors"][id].is_null();
        if d["state"] == "loaned" {
            let Some(l) = rows(
                &tx,
                "SELECT * FROM leases WHERE device=? AND state='active'",
                [id],
            )?
            .pop() else {
                continue;
            };
            let lid = field(&l, "id")?;
            let owner: Option<String> = tx.query_row(
                "SELECT (SELECT value FROM meta WHERE key='request_owner:'||?)",
                [l["request"].as_str()],
                |r| r.get(0),
            )?;
            let status = owner
                .map(|v| serde_json::from_str(&v))
                .transpose()?
                .as_ref()
                .map_or(owner::State::Alive, owner::state);
            let changed = !ok
                || obs["online"] != true
                || ["serial", "transport", "identity"]
                    .iter()
                    .any(|k| obs[k] != d["observation"][k]);
            let remote = d["kind"] == "remote-emulator";
            let channel_bad = remote && !host.channels.get_mut(lid).is_some_and(|c| c.current(obs));
            let expired = l["deadline"].as_f64().is_none_or(|v| v <= clock.0);
            if changed || channel_bad || expired || status != owner::State::Alive {
                let reason = if changed || channel_bad {
                    if remote {
                        "remote_connection_unproven"
                    } else if !ok {
                        "observation_untrusted"
                    } else {
                        "connection_changed"
                    }
                } else if expired {
                    "lease_expired"
                } else if status == owner::State::Unknown {
                    "borrower_process_unknown"
                } else {
                    "borrower_process_exited"
                };
                tx.execute(
                    "UPDATE leases SET state='revoked',reason=? WHERE id=?",
                    params![reason, lid],
                )?;
                tx.execute(
                    "UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?",
                    [id],
                )?;
                leases::audit(
                    &tx,
                    epoch,
                    "device_quarantined",
                    &l,
                    None,
                    json!({"reason":reason}),
                )?;
                if remote && host.close_remote(&tx, lid) {
                    leases::close(&tx, epoch, &l, reason)?
                }
                let pending:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM operations WHERE device=? AND state IN ('running','unknown','waiting','prepared'))",[id],|r|r.get(0))?;
                if !pending
                    && !changed
                    && trusted
                    && d["kind"] == "emulator"
                    && status != owner::State::Unknown
                {
                    stop_jobs.push(reserve_stop(&tx, epoch, &d, Some(l), reason)?)
                }
            }
            continue;
        }
        if !matches!(
            d["state"].as_str(),
            Some("available" | "offline" | "quarantined")
        ) {
            continue;
        }
        let available = ok
            && (obs["online"] == true
                || (d["kind"] == "emulator" && trusted && obs["booting"] != true));
        let mut state = if !ok || d["state"] == "quarantined" {
            "quarantined"
        } else if available {
            "available"
        } else {
            "offline"
        };
        if d["kind"] == "emulator" && obs["online"] == true {
            let owned: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM claims WHERE key=? AND device=? AND state='live')",
                params![obs["serial"].as_str(), id],
                |r| r.get(0),
            )?;
            if !owned {
                state = "quarantined";
                tx.execute(
                    "INSERT OR IGNORE INTO claims VALUES(?,?,'foreign',NULL)",
                    params![obs["serial"].as_str(), id],
                )?;
            }
        }
        if ok
            && trusted
            && d["kind"] == "emulator"
            && obs["online"] == false
            && obs["booting"] != true
        {
            tx.execute("DELETE FROM claims WHERE device=? AND state='live' AND NOT EXISTS(SELECT 1 FROM leases WHERE device=? AND state!='closed')",params![id,id])?;
        }
        let eligible_for_release=ok && d["state"]=="quarantined" && obs["online"]==true && ["serial","transport","identity"].iter().all(|k|obs[k]==d["observation"][k]) &&
            !tx.query_row("SELECT EXISTS(SELECT 1 FROM leases WHERE device=?1 AND state!='closed' UNION ALL SELECT 1 FROM operations WHERE device=?1 AND state IN ('prepared','running','waiting','unknown') UNION ALL SELECT 1 FROM claims WHERE device=?1 AND state!='live')",[id],|r|r.get::<_,bool>(0))?;
        if eligible_for_release {
            let n = host.stable_passes.entry(id.into()).or_insert(0);
            *n += 1;
            if *n >= 2 {
                state = "available";
                host.stable_passes.remove(id);
                event(
                    &tx,
                    epoch,
                    "auto_unquarantined",
                    Some(id),
                    None,
                    json!({"passes":2,"serial":obs["serial"],"transport":obs["transport"],"identity":obs["identity"]}),
                )?;
            }
        } else {
            host.stable_passes.remove(id);
        }
        if *obs != d["observation"] && ok {
            tx.execute(
                "INSERT INTO bindings(device,observation,epoch,at) VALUES(?,?,?,?)",
                params![id, obs.to_string(), epoch, wall()],
            )?;
            event(&tx, epoch, "identity_observed", Some(id), None, obs.clone())?;
        }
        if state != d["state"] || d["observation"] != *obs {
            tx.execute(
                "UPDATE devices SET state=?,observation=?,observed=?,version=version+1 WHERE id=?",
                params![state, obs.to_string(), wall(), id],
            )?;
        }
    }
    host.inventory = f.clone();
    *observation = f.clone();
    observation["complete"] = json!(
        f["complete"] == true
            && trusted
            && f["device_errors"].as_object().is_some_and(|e| e.is_empty())
    );
    tx.commit()?;
    let mut jobs = Vec::new();
    let available = list(&lib.db)?;
    for r in rows(
        &lib.db,
        "SELECT * FROM requests WHERE state='queued' ORDER BY seq",
        [],
    )? {
        let rid = field(&r, "id")?;
        let own: String = lib.db.query_row(
            "SELECT value FROM meta WHERE key='request_owner:'||?",
            [rid],
            |r| r.get(0),
        )?;
        let status = owner::state(&serde_json::from_str(&own)?);
        if status != owner::State::Alive || r["deadline"].as_f64().is_none_or(|v| v <= monotonic())
        {
            let state = if status == owner::State::Alive {
                "timed_out"
            } else {
                "cancelled"
            };
            lib.db.execute(
                "UPDATE requests SET state=? WHERE id=?",
                params![state, rid],
            )?;
            continue;
        }
        if let Some(d) = available
            .iter()
            .find(|d| eligible(d, &r, &f) && !jobs.iter().any(|j: &Job| j.device["id"] == d["id"]))
        {
            let id = field(d, "id")?;
            let occupied: bool = lib.db.query_row(
                "SELECT EXISTS(SELECT 1 FROM leases WHERE device=? AND state!='closed')",
                [id],
                |r| r.get(0),
            )?;
            if occupied {
                continue;
            }
            if d["kind"] == "emulator" && d["observation"]["online"] != true {
                let claims: i64 = lib
                    .db
                    .query_row("SELECT count(*) FROM claims", [], |r| r.get(0))?;
                let starting: bool = lib.db.query_row(
                    "SELECT EXISTS(SELECT 1 FROM claims WHERE state='reserved')",
                    [],
                    |r| r.get(0),
                )?;
                if starting
                    || claims >= lib.capacity
                    || f["instances"].as_array().map_or(0, Vec::len) >= lib.capacity as usize
                {
                    continue;
                }
            }
            jobs.push(reserve(lib, d, &r)?)
        }
    }
    for d in rows(&lib.db,"SELECT d.* FROM devices d JOIN emulator_retention r ON r.device=d.id WHERE d.state='available' AND r.expires_at<=?",[wall()])?{
        if trusted&&d["observation"]["online"]==true{
            let tx=lib.db.transaction()?;stop_jobs.push(reserve_stop(&tx,&lib.epoch,&d,None,"emulator_retention_expired")?);tx.commit()?;
        }
    }
    drop(g);
    for job in jobs {
        let shared = s.clone();
        thread::spawn(move || {
            let _ = execute_job(&shared, &job);
        });
    }
    for job in stop_jobs {
        let shared = s.clone();
        thread::spawn(move || {
            let _ = execute_stop(&shared, &job);
        });
    }
    Ok(())
}
fn eligible(d: &Value, r: &Value, f: &Value) -> bool {
    let b = &r["body"];
    let id = d["id"].as_str().unwrap_or("");
    if d["state"] != "available"
        || !f["device_errors"][id].is_null()
        || !f["devices"][id].is_object()
    {
        return false;
    }
    if d["kind"] == "emulator" && f["capacity_trusted"] != true {
        return false;
    }
    if d["kind"] == "remote-emulator" && (b["device"] != id || b["kind"] != d["kind"]) {
        return false;
    }
    if !b["device"].is_null() && b["device"] != id || b["kind"] != "any" && b["kind"] != d["kind"] {
        return false;
    }
    !b["requires"].as_object().is_some_and(|m| {
        m.iter().any(|(k, v)| {
            let c = &d["spec"]["capabilities"][k];
            c != v && c.to_string() != v.as_str().unwrap_or("")
        })
    })
}
struct Job {
    device: Value,
    lease: String,
    op: String,
    fence: i64,
}
fn reserve(lib: &mut crate::ledger::Ledger, d: &Value, r: &Value) -> Result<Job> {
    let tx = lib.db.transaction()?;
    let id = field(d, "id")?;
    let rid = field(r, "id")?;
    let lid = random_id(16)?;
    let op = random_id(16)?;
    let fence = d["fence"].as_i64().unwrap_or(0) + 1;
    let now = monotonic();
    tx.execute(
        "UPDATE devices SET state='preparing',fence=? WHERE id=?",
        params![fence, id],
    )?;
    tx.execute("DELETE FROM emulator_retention WHERE device=?", [id])?;
    tx.execute("UPDATE requests SET state='preparing' WHERE id=?", [rid])?;
    tx.execute("INSERT INTO leases SELECT ?,?,?,?,?,value,?,?,'reserved',?,?,?,?,NULL,NULL FROM meta WHERE key='request_auth:'||?",params![lid,rid,id,r["borrower"].as_str(),r["session"].as_str(),fence,lib.epoch,now,now,now+1800.,now+7200.,rid])?;
    tx.execute(
        "INSERT INTO operations VALUES(?,?,?,'prepare','running',?,?,?,NULL,?)",
        params![
            op,
            id,
            lid,
            lib.epoch,
            fence,
            d["observation"].to_string(),
            wall()
        ],
    )?;
    if d["kind"] == "emulator" && d["observation"]["online"] != true {
        tx.execute(
            "INSERT INTO claims VALUES(?,?,'reserved',?)",
            params![format!("reservation:{op}"), id, op],
        )?;
    }
    tx.commit()?;
    Ok(Job {
        device: d.clone(),
        lease: lid,
        op,
        fence,
    })
}
fn execute_job(s: &Shared, j: &Job) -> Result<()> {
    let d = &j.device;
    let id = field(d, "id")?;
    let (devices, root, peers) = {
        let g = lock(s)?;
        (
            list(&g.lib.db)?,
            g.lib.dir.clone(),
            g.host.as_ref().unwrap().peers.clone(),
        )
    };
    let mut channel = None;
    let outcome = (|| {
        if d["kind"] == "remote-emulator" {
            let obs = remote::probe(d, &root, &peers)?;
            let c = remote::Channel::open(d, &obs, &root, &peers)?;
            channel = Some(c);
            return Ok((obs, json!({"healthy":true,"recoveries":[]})));
        }
        let mut f = android::observe(&devices)?;
        let mut obs = f["devices"][id].clone();
        if d["kind"] == "emulator" && d["observation"]["online"] != true {
            if f["capacity_trusted"] != true
                || obs["online"] != false
                || obs["booting"] == true
                || obs["trusted"] == false
            {
                return Err(fault("startup_authority_changed", 5));
            }
            android::launch(d, &j.op)?;
            let until = Instant::now() + Duration::from_secs(90);
            loop {
                f = android::observe(&devices)?;
                obs = f["devices"][id].clone();
                if f["capacity_trusted"] == true
                    && obs["online"] == true
                    && obs["launch_id"] == j.op
                    && android::ready(&obs).is_ok()
                {
                    break;
                }
                if Instant::now() >= until {
                    return Err(fault("emulator_readiness_unproven", 5));
                }
                thread::sleep(Duration::from_millis(500));
            }
        } else if obs["serial"] != d["observation"]["serial"]
            || obs["transport"] != d["observation"]["transport"]
        {
            return Err(fault("prepare_binding_changed", 5));
        }
        if obs["online"] != true || obs["identity"] != d["observation"]["identity"] {
            return Err(fault("prepare_identity_unproven", 5));
        }
        let result = android::prepare(d, &obs)?;
        Ok((obs, result))
    })();
    let mut g = lock(s)?;
    let Service { lib, host, .. } = &mut *g;
    let tx = lib.db.transaction()?;
    let valid:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM leases l JOIN devices d ON d.id=l.device WHERE l.id=? AND l.state='reserved' AND d.state='preparing' AND d.fence=? AND l.epoch=?)",params![j.lease,j.fence,lib.epoch],|r|r.get(0))?;
    let owner:String=tx.query_row("SELECT m.value FROM meta m JOIN leases l ON m.key='request_owner:'||l.request WHERE l.id=?",[&j.lease],|r|r.get(0))?;
    let result = outcome.and_then(|ok| {
        if valid && owner::state(&serde_json::from_str(&owner)?) == owner::State::Alive {
            Ok(ok)
        } else {
            Err(fault("preparation_superseded", 5))
        }
    });
    match result {
        Ok((obs, prep)) => {
            if let Some(c) = channel {
                let mut record = c.record.clone();
                record["lease"] = json!(j.lease);
                record["device"] = d["id"].clone();
                record["closed"] = json!(false);
                tx.execute(
                    "INSERT INTO meta VALUES('remote_connection:'||?,?)",
                    params![field(&record, "id")?, record.to_string()],
                )?;
                tx.execute(
                    "INSERT OR REPLACE INTO meta VALUES('remote_selector:'||?,?)",
                    params![j.lease, c.selector().to_string()],
                )?;
                host.as_mut().unwrap().channels.insert(j.lease.clone(), c);
            }
            let now = monotonic();
            tx.execute("UPDATE leases SET state='active',start=?,heartbeat=?,deadline=?,maximum=? WHERE id=?",params![now,now,now+1800.,now+7200.,j.lease])?;
            tx.execute(
                "UPDATE devices SET state='loaned',observation=?,observed=? WHERE id=?",
                params![obs.to_string(), wall(), id],
            )?;
            tx.execute("UPDATE requests SET state='active' WHERE id=(SELECT request FROM leases WHERE id=?)",[&j.lease])?;
            tx.execute(
                "DELETE FROM claims WHERE operation=? AND state='reserved'",
                [&j.op],
            )?;
            if d["kind"] == "emulator" {
                tx.execute(
                    "INSERT OR REPLACE INTO claims VALUES(?,?,'live',NULL)",
                    params![obs["serial"].as_str(), id],
                )?;
            }
            tx.execute(
                "UPDATE operations SET state='completed',result=? WHERE id=?",
                params![prep.to_string(), j.op],
            )?;
            leases::audit(
                &tx,
                &lib.epoch,
                "lease_active",
                &json!({"id":j.lease,"device":id}),
                Some(&j.op),
                json!({"preparation":prep,"baseline":"retained; not clean-certified"}),
            )?;
        }
        Err(e) => {
            tx.execute(
                "UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?",
                [id],
            )?;
            tx.execute(
                "UPDATE operations SET state='unknown',result=? WHERE id=?",
                params![e.0.to_string(), j.op],
            )?;
            tx.execute(
                "UPDATE leases SET state='revoked',reason=? WHERE id=?",
                params![e.0["reason"].as_str(), j.lease],
            )?;
            tx.execute("UPDATE requests SET state='failed' WHERE id=(SELECT request FROM leases WHERE id=?)",[&j.lease])?;
            tx.execute(
                "UPDATE claims SET state='uncertain' WHERE operation=?",
                [&j.op],
            )?;
        }
    }
    tx.commit()?;
    Ok(())
}
struct StopJob {
    d: Value,
    l: Option<Value>,
    op: String,
    reason: String,
}
fn reserve_stop(
    db: &Connection,
    epoch: &str,
    d: &Value,
    l: Option<Value>,
    reason: &str,
) -> Result<StopJob> {
    let op = random_id(16)?;
    let id = field(d, "id")?;
    db.execute("UPDATE devices SET state='returning' WHERE id=?", [id])?;
    db.execute("INSERT INTO operations SELECT ?,id,?,?,'running',?,fence,observation,NULL,? FROM devices WHERE id=?",params![op,l.as_ref().and_then(|l|l["id"].as_str()),if l.is_some(){"auto-reclaim"}else{"emulator-retention-stop"},epoch,wall(),id])?;
    Ok(StopJob {
        d: d.clone(),
        l,
        op,
        reason: reason.into(),
    })
}
fn execute_stop(s: &Shared, j: &StopJob) -> Result<()> {
    let id = field(&j.d, "id")?;
    let devices = {
        let g = lock(s)?;
        list(&g.lib.db)?
    };
    let result = (|| {
        let f = android::observe(&devices)?;
        let obs = &f["devices"][id];
        let prior = &j.d["observation"];
        if f["capacity_trusted"] != true
            || obs["trusted"] == false
            || ["identity", "serial", "transport", "launch_id"]
                .iter()
                .any(|k| obs[k] != prior[k])
        {
            return Err(fault("stop_binding_changed", 5));
        }
        android::stop(&j.d, obs)?;
        let until = Instant::now() + Duration::from_secs(35);
        loop {
            let f = android::observe(&devices)?;
            let obs = &f["devices"][id];
            if f["capacity_trusted"] == true
                && obs["online"] == false
                && obs["booting"] != true
                && obs["identity"] == prior["identity"]
            {
                return Ok(obs.clone());
            }
            if Instant::now() >= until {
                return Err(fault("emulator_stop_unconfirmed", 5));
            }
            thread::sleep(Duration::from_millis(300));
        }
    })();
    let mut g = lock(s)?;
    let lib = &mut g.lib;
    let tx = lib.db.transaction()?;
    if let Ok(obs) = result {
        if let Some(l) = &j.l {
            leases::close(&tx, &lib.epoch, l, &j.reason)?
        }
        tx.execute("UPDATE devices SET state='available',fence=fence+1,observation=?,observed=? WHERE id=?",params![obs.to_string(),wall(),id])?;
        tx.execute("DELETE FROM claims WHERE device=?", [id])?;
        tx.execute("DELETE FROM emulator_retention WHERE device=?", [id])?;
        tx.execute(
            "UPDATE operations SET state='completed' WHERE id=?",
            [&j.op],
        )?;
    } else {
        tx.execute(
            "UPDATE devices SET state='quarantined',fence=fence+1 WHERE id=?",
            [id],
        )?;
        tx.execute("UPDATE claims SET state='uncertain' WHERE device=?", [id])?;
        tx.execute("UPDATE operations SET state='unknown' WHERE id=?", [&j.op])?;
    }
    tx.commit()?;
    Ok(())
}
pub fn reconcile(s: &mut Service, a: &Value) -> Result<Value> {
    if a["device"].is_null() {
        return Ok(s.observation.clone());
    }
    let id = field(a, "device")?;
    let reason = field(a, "reason")?;
    if reason.trim().is_empty() {
        return Err(fault("reconciliation_reason_required", 2));
    }
    let devices = list(&s.lib.db)?;
    let d = devices
        .iter()
        .find(|d| d["id"] == id)
        .ok_or_else(|| fault("device_not_found", 2))?;
    let f = snapshot(&devices, &s.lib.dir, &s.host.as_ref().unwrap().peers)?;
    let obs = &f["devices"][id];
    if !obs.is_object()
        || obs["trusted"] == false
        || !f["device_errors"][id].is_null()
        || (d["kind"] == "emulator" && (f["capacity_trusted"] != true || obs["booting"] == true))
    {
        return Err(fault("reconciliation_observation_untrusted", 5));
    }
    let tx = s.lib.db.transaction()?;
    let in_flight: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM operations WHERE device=? AND state='running')",
        [id],
        |r| r.get(0),
    )?;
    if in_flight {
        return Err(fault("device_operation_in_progress", 5));
    }
    if a["operations_ended"] == true {
        tx.execute("UPDATE operations SET state='operator_verified_ended' WHERE device=? AND (state='unknown' OR (state IN ('prepared','waiting') AND fence<?))",params![id,d["fence"].as_i64()])?;
    }
    let pending:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM operations WHERE device=? AND state IN ('prepared','waiting','unknown'))",[id],|r|r.get(0))?;
    let l = rows(
        &tx,
        "SELECT * FROM leases WHERE device=? AND state!='closed'",
        [id],
    )?
    .pop();
    if pending || (a["stopped"] != true && (l.is_some() || d["state"] == "quarantined")) {
        return Ok(json!({"state":d["state"],"occupancy_retained":l.is_some()}));
    }
    if let Some(lease) = &l {
        if d["kind"] == "remote-emulator"
            && !s
                .host
                .as_mut()
                .unwrap()
                .close_remote(&tx, field(lease, "id")?)
        {
            return Err(fault("remote_connection_unproven", 5));
        }
        if d["kind"] != "remote-emulator" && obs["online"] == true {
            android::ready(obs)?
        }
        if d["kind"] == "physical" && obs["online"] != true {
            return Err(fault("physical_offline", 5));
        }
        tx.execute(
            "UPDATE handoffs SET state='completed' WHERE lease=?",
            [field(lease, "id")?],
        )?;
        leases::close(&tx, &s.lib.epoch, lease, reason)?;
    }
    if d["kind"] == "emulator" && obs["online"] == true && a["stopped"] == true {
        tx.execute(
            "INSERT OR REPLACE INTO claims VALUES(?,?,'live',NULL)",
            params![obs["serial"].as_str(), id],
        )?;
    }
    let state = if obs["online"] == true || d["kind"] == "emulator" {
        "available"
    } else {
        "offline"
    };
    tx.execute(
        "UPDATE devices SET state=?,observation=?,observed=? WHERE id=?",
        params![state, obs.to_string(), wall(), id],
    )?;
    event(
        &tx,
        &s.lib.epoch,
        "operator_reconciled",
        Some(id),
        None,
        json!({"reason":reason,"old_client_stopped":a["stopped"]}),
    )?;
    tx.commit()?;
    Ok(json!({"state":if l.is_some(){"closed"}else{state},"occupancy_retained":false}))
}
