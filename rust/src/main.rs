mod android;
mod args;
mod avd_storage;
mod commands;
mod discovery;
mod fixture;
mod host;
mod inventory;
mod leases;
mod ledger;
mod owner;
mod remote;
mod requests;
mod restore;
mod runtime;
mod service;
use args::{Cli, Command};
use clap::Parser;
use runtime::*;
use serde_json::{json, Value};
use std::{
    fs,
    path::Path,
    thread,
    time::{Duration, Instant},
};
fn wait_duration(seconds: f64) -> Result<Duration> {
    if !(0.0..=86400.0).contains(&seconds) {
        return Err(fault("invalid_wait", 2));
    }
    Ok(Duration::from_secs_f64(seconds))
}
fn task_description(a: &args::BorrowArgs) -> Result<&str> {
    let t = a.task.as_deref().unwrap_or("").trim();
    let code = if t.is_empty() {
        "borrow_task_required"
    } else {
        let same = [Some(&a.session), Some(&a.request_key), a.device.as_ref()]
            .into_iter()
            .flatten()
            .any(|s| s.trim().to_lowercase() == t.to_lowercase());
        if !same
            && t.chars().any(char::is_alphabetic)
            && t.chars().any(|c| {
                (!c.is_ascii() && c.is_alphabetic()) || c.is_whitespace() || "!?。！？".contains(c)
            })
        {
            return Ok(t);
        }
        "borrow_task_must_describe_purpose"
    };
    let mut e = fault(code, 2);
    e.0["details"] = json!({"remedy":"Describe what this device borrow is for in a human-readable sentence with --task; do not use the session ID, request key, or device ID as the purpose."});
    Err(e)
}
fn execute(cli: Cli) -> Result<(Value, i32)> {
    let runtime = match &cli.test_runtime {
        Some(p) => p.clone(),
        None => home()?.join(".device-library-runtime"),
    };
    if let Command::Serve(ref a) = cli.command {
        return service::serve(&runtime, cli.test_runtime.is_some(), a).map(|_| (Value::Null, 0));
    }
    if cli.test_runtime.is_some()
        && fs::read(runtime.join("library.json"))
            .ok()
            .and_then(|v| serde_json::from_slice::<Value>(&v).ok())
            .is_none_or(|v| v["test"] != true)
    {
        return Err(fault("test_endpoint_requires_fake_manifest", 6));
    }
    let mut token = String::new();
    if let Some(p) = cli.credential_file.as_ref() {
        if p.try_exists()? {
            token = credential(p)?
        }
    }
    let (cmd, mut args) = match &cli.command {
        Command::RemoteHostKey { target } | Command::RemoteDiscover { target, .. } => {
            if cli.test_runtime.is_some() {
                return Err(fault("discovery_requires_local_host", 2));
            }
            let result = match &cli.command {
                Command::RemoteDiscover { host_key, .. } => remote::catalog(target, host_key)?,
                _ => remote::host_key(target)?,
            };
            return Ok((json!({"schema_version":1,"ok":true,"result":result}), 0));
        }
        Command::Discover => {
            if cli.test_runtime.is_some() {
                return Err(fault("discovery_requires_local_host", 2));
            }
            return Ok((
                json!({"schema_version":1,"ok":true,"result":discovery::scan()?}),
                0,
            ));
        }
        Command::Serve(_) => unreachable!(),
        Command::Restore(a) => {
            return Ok((
                json!({"schema_version":1,"ok":true,"result":restore::run(&runtime,&token,Path::new(&a.data_dir),Path::new(&a.path))?}),
                0,
            ))
        }
        Command::Borrow(a) => {
            let task = task_description(a)?;
            let owner = match a.owner_pid {
                None => owner::automatic()? as i64,
                Some(p) if p > 1 => p,
                _ => return Err(fault("borrow_requires_owner_pid", 2)),
            };
            wait_duration(a.wait)?;
            if a.kind == "remote-emulator" && a.device.is_none() {
                return Err(fault("remote_emulator_requires_device", 2));
            }
            let path = cli
                .credential_file
                .as_ref()
                .ok_or_else(|| fault("borrow_requires_credential_file", 2))?;
            if token.is_empty() {
                let value = random_id(32)?;
                private_file(path, value.as_bytes())?;
                token = credential(path)?;
            }
            let mut requires = serde_json::Map::new();
            for entry in &a.requires {
                let (k, v) = entry
                    .split_once('=')
                    .ok_or_else(|| fault("invalid_input_or_io_failure", 2))?;
                requires.insert(k.into(), json!(v));
            }
            if !a.queue_timeout.is_finite() {
                return Err(fault("invalid_queue_timeout", 2));
            }
            (
                "borrow",
                json!({"borrower":a.borrower,"session":a.session,"key":a.request_key,"owner_pid":owner,"body":{"kind":a.kind,"task":task,"device":a.device,"requires":requires,"queue_timeout":a.queue_timeout}}),
            )
        }
        Command::Request(a) if a.verb == "find" => {
            if a.id.is_some()
                || [&a.borrower, &a.session, &a.request_key]
                    .iter()
                    .any(|s| s.as_deref().unwrap_or("").is_empty())
            {
                return Err(fault(
                    "request_find_requires_borrower_session_request_key",
                    2,
                ));
            }
            (
                "find_request",
                json!({"borrower":a.borrower,"session":a.session,"key":a.request_key}),
            )
        }
        Command::Request(a) => (
            if a.verb == "cancel" {
                "cancel"
            } else {
                "request"
            },
            json!({"id":a.id.as_ref().ok_or_else(||fault("request_id_required",2))?}),
        ),
        Command::Lease(a) => (
            if a.verb == "renew" { "renew" } else { "lease" },
            json!({"id":a.id}),
        ),
        Command::Handoff(a) => ("acknowledge", json!({"id":a.id,"state":a.state})),
        Command::Operation(a) if a.verb == "end" => (
            "operation_end",
            json!({"id":a.id,"reason":a.reason.as_ref().filter(|x|!x.is_empty()).ok_or_else(||fault("operation_end_reason_required",2))?,"stopped":a.old_client_stopped}),
        ),
        Command::Operation(a) => ("operation", json!({"id":a.id})),
        Command::Cancel(a) => ("cancel", json!({"id":a.id})),
        Command::Return(a) => {
            wait_duration(a.wait)?;
            if a.wait > 0.0 && !a.stopped {
                return Err(fault("return_wait_requires_stopped_attestation", 2));
            }
            ("return", json!({"id":a.id,"reason":a.reason}))
        }
        Command::Recover(a) => ("recover", json!({"id":a.id,"kind":a.kind})),
        Command::Devices(a) => match a.verb.as_str() {
            "list" => ("devices", json!({})),
            "register" => {
                let (Some(kind), Some(alias), Some(file)) = (&a.kind, &a.alias, &a.spec_file)
                else {
                    return Err(fault("registration_requires_kind_alias_spec", 2));
                };
                (
                    "register",
                    json!({"kind":kind,"alias":alias,"spec":serde_json::from_slice::<Value>(&fs::read(file)?)?}),
                )
            }
            "retire" => {
                if a.reason.as_deref().unwrap_or("").is_empty() || a.id.is_none() {
                    return Err(fault("retirement_requires_id_reason", 2));
                }
                (
                    "retire",
                    json!({"id":a.id,"reason":a.reason,"stopped":a.old_client_stopped}),
                )
            }
            _ => (
                "delete",
                json!({"id":a.id.as_ref().ok_or_else(||fault("deletion_requires_id",2))?}),
            ),
        },
        Command::History(a) => (
            "history",
            json!({"after":a.after,"device":a.device,"lease":a.lease,"task":a.task}),
        ),
        Command::Watch(a) => (
            "watch",
            json!({"after":a.after,"device":a.device,"lease":a.lease,"task":a.task}),
        ),
        Command::Audit(a) => (
            "audit",
            json!({"after":a.after,"device":a.device,"lease":a.lease,"task":a.task}),
        ),
        Command::Reconcile(a) => (
            "reconcile",
            json!({"device":a.device,"reason":a.reason,"stopped":a.old_client_stopped,"operations_ended":a.old_operations_ended}),
        ),
        Command::Backup(a) => ("backup", json!({"path":a.path})),
        Command::MenuStatus => ("menu_status", json!({})),
        Command::Doctor => ("doctor", json!({})),
        Command::Retention => ("retention", json!({})),
        Command::Shutdown => ("shutdown", json!({})),
    };
    let rpc = |op, payload: &Value| call(&runtime, op, payload, &token);
    let mut response = rpc(cmd, &args)?;
    if let Command::Return(a) = &cli.command {
        let h = &response["result"];
        if h["state"] == "awaiting_stop" && !a.stopped {
            let id = h["id"].clone();
            response["result"]["next_action"] = json!({"command":"handoff acknowledge","handoff_id":id,"state":"stopped","requires":"Stop all direct actions and streams before acknowledging"});
        } else if a.stopped && matches!(h["state"].as_str(), Some("awaiting_stop" | "acknowledged"))
        {
            response = rpc("acknowledge", &json!({"id":h["id"],"state":"stopped"}))?;
        }
        let deadline = Instant::now() + wait_duration(a.wait)?;
        while a.stopped
            && matches!(
                response["result"]["state"].as_str(),
                Some("returning" | "in_progress")
            )
            && Instant::now() < deadline
        {
            thread::sleep((deadline - Instant::now()).min(Duration::from_millis(200)));
            response = rpc("lease", &json!({"id":a.id}))?;
        }
    }
    if let Command::Borrow(a) = &cli.command {
        let deadline = Instant::now() + wait_duration(a.wait)?;
        while matches!(
            response["result"]["state"].as_str(),
            Some("queued" | "preparing")
        ) && Instant::now() < deadline
        {
            thread::sleep((deadline - Instant::now()).min(Duration::from_millis(200)));
            response = rpc("request", &json!({"id":response["result"]["id"]}))?;
        }
    }
    if matches!(cli.command,Command::Watch(ref a) if a.follow) {
        while response["ok"] == true {
            println!("{response}");
            if let Some(last) = response["result"]["events"]
                .as_array()
                .and_then(|a| a.last())
            {
                args["after"] = last["seq"].clone();
            }
            thread::sleep(Duration::from_secs(1));
            response = rpc("watch", &args)?;
        }
    }
    let state = response["result"]["state"].as_str().unwrap_or("");
    let record = matches!(
        cli.command,
        Command::Borrow(_) | Command::Request(_) | Command::Lease(_)
    );
    let code = if response["ok"] != true {
        response["exit_code"].as_i64().unwrap_or(2) as i32
    } else if record && matches!(state, "expired" | "fenced") {
        4
    } else if record && matches!(state, "revoked" | "failed")
        || matches!(cli.command, Command::Borrow(_)) && matches!(state, "closed" | "cancelled")
        || matches!(cli.command, Command::Return(_)) && matches!(state, "expired" | "revoked")
        || state == "quarantined"
    {
        5
    } else if matches!(
        state,
        "queued"
            | "preparing"
            | "timed_out"
            | "awaiting_stop"
            | "acknowledged"
            | "returning"
            | "recovering"
            | "in_progress"
    ) {
        3
    } else {
        0
    };
    Ok((response, code))
}
fn main() {
    if std::env::args_os()
        .nth(1)
        .is_some_and(|s| s == "__channel_guard")
    {
        std::process::exit(remote::guard());
    }
    let (out, code) = execute(Cli::parse()).unwrap_or_else(|f| {
        let code = f.0["exit_code"].as_i64().unwrap_or(2) as i32;
        (f.0, code)
    });
    if !out.is_null() {
        println!("{out}");
    }
    std::process::exit(code);
}
