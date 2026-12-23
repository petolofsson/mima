//! Native stdio adapter. Verification command execution is CLI only.
use mima_core::{Engine, Error, Mima, Result, evidence, sanitize};
use serde_json::{Value, json};
use std::{
    io::{BufRead, Write},
    path::Path,
};

pub fn tools() -> Value {
    let mut list: Vec<Value> =
        serde_json::from_str(include_str!("tools.json")).expect("embedded tools");
    for t in &mut list {
        if matches!(
            t["name"].as_str(),
            Some("mima_read" | "mima_decision" | "mima_next")
        ) {
            t["inputSchema"]["properties"]["scope"] =
                json!({"type":"string","enum":["general","project"]});
        }
    }
    json!(list)
}
fn invalid(s: &str) -> Error {
    Error::Invalid(s.into())
}
pub fn validate(name: &str, a: &Value) -> Result<()> {
    let ts = tools();
    let t = ts
        .as_array()
        .unwrap()
        .iter()
        .find(|t| t["name"] == name)
        .ok_or_else(|| invalid("unknown tool"))?;
    let schema = &t["inputSchema"];
    for k in schema["required"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
    {
        if a.get(k).is_none() {
            return Err(invalid(&format!("missing {k}")));
        }
    }
    for (k, v) in a
        .as_object()
        .ok_or_else(|| invalid("expected arguments object"))?
    {
        let p = &schema["properties"][k];
        let ok = match p["type"].as_str() {
            Some("string") => v.is_string(),
            Some("boolean") => v.is_boolean(),
            Some("integer") => v
                .as_u64()
                .is_some_and(|n| n >= p["minimum"].as_u64().unwrap_or(0)),
            Some("array") => v
                .as_array()
                .is_some_and(|xs| xs.iter().all(Value::is_string)),
            _ => false,
        };
        if !ok || p["enum"].as_array().is_some_and(|xs| !xs.contains(v)) {
            return Err(invalid(&format!("invalid argument {k}")));
        }
    }
    Ok(())
}
pub fn dispatch(
    engine: &mut Engine,
    db: &mut Mima,
    name: &str,
    a: &Value,
    actor: &str,
) -> Result<Value> {
    let opt = |k: &str| a[k].as_str();
    let req = |k: &str| opt(k).ok_or_else(|| invalid(&format!("missing {k}")));
    let flag = |k: &str| a[k].as_bool().unwrap_or(false);
    let cwd = opt("cwd")
        .map(std::path::PathBuf::from)
        .unwrap_or(std::env::current_dir()?);
    if !cwd.is_absolute() || !cwd.is_dir() {
        return Err(invalid("cwd must be absolute"));
    }
    let scope = opt("scope").unwrap_or("project");
    let project = match scope {
        "project" => match opt("project") {
            Some(p) => {
                if opt("cwd").is_some() && db.project_at(&cwd)?.is_some_and(|actual| actual != p) {
                    return Err(Error::Conflict("project mismatch".into()));
                }
                Some(p.to_owned())
            }
            None if name == "mima_wait" || name == "mima_import" => None,
            None => db.project_at(&cwd)?,
        },
        "general" | "all"
            if opt("project").is_none() && (scope != "all" || name == "mima_search") =>
        {
            None
        }
        _ => return Err(invalid("invalid scope")),
    };
    let p = project.as_deref();
    let selected = || p.ok_or_else(|| invalid("project required"));
    let mut out = match name {
        "mima_next" => db.overview(
            p,
            scope == "general",
            flag("compact"),
            p.is_some() && opt("project").is_none(),
        )?,
        "mima_search" => {
            req("query")?;
            let mut q = a.clone();
            q.as_object_mut()
                .ok_or_else(|| invalid("search arguments"))?
                .remove("cwd");
            q["project"] = json!(p);
            engine.search(db, &serde_json::from_value(q)?)?
        }
        "mima_read" => db.read(
            p,
            req("id")?,
            a["offset"].as_u64().unwrap_or(0) as usize,
            flag("outline_only"),
            opt("section"),
        )?,
        "mima_ask" => db.ask_with(
            p,
            req("prompt")?,
            None,
            a["copy"].as_bool().unwrap_or(true),
            actor,
        )?,
        "mima_wait" => {
            if let (Some(_), Some(id)) = (opt("cwd"), opt("request_id"))
                && let Some(linked) = db.project_at(&cwd)?
            {
                db.require_scope(&id.trim().to_ascii_lowercase(), Some(&linked))?;
            }
            db.wait_at(
                &cwd,
                opt("request_id"),
                a["timeout"].as_u64().unwrap_or(1800),
                actor,
            )?
        }
        "mima_import" => {
            let selected = if scope == "general" { Some("") } else { p };
            let request = opt("request_id");
            let body = Some(req("content")?);
            let provider = opt("provider");
            let mut result = if opt("cwd").is_some() {
                db.capture_at(&cwd, selected, request, body, provider, false, true, actor)?
            } else {
                db.capture(selected, request, body, provider, false, true, actor)?
            };
            if ["findings", "uncertainties", "citations", "tags", "summary"]
                .iter()
                .any(|k| a.get(*k).is_some())
            {
                let id = result["report_id"]
                    .as_str()
                    .ok_or_else(|| invalid("missing imported report id"))?
                    .to_owned();
                match db.review_with(&id, a, actor, true) {
                    Ok(review) => result["draft_digest"] = review["digest"].clone(),
                    Err(Error::Conflict(e)) if e == "already_reviewed" => {
                        result["draft_skipped"] = json!(e)
                    }
                    Err(e) => {
                        return Err(Error::Invalid(format!(
                            "report {id} imported but draft failed: {e}"
                        )));
                    }
                }
            }
            result
        }
        "mima_decision" => match req("action")? {
            "add" => {
                let mut fields = json!({});
                for k in ["choice", "rationale", "rules_out", "reports", "supersedes"] {
                    if let Some(v) = a.get(k) {
                        fields[k] = v.clone()
                    }
                }
                engine.decide(db, selected()?, &serde_json::from_value(fields)?, actor)?
            }
            "review" => {
                let k = req("report_id")?;
                db.require_scope(k, p)?;
                db.review_with(k, a, actor, false)?
            }
            "implement" => {
                let k = req("decision_id")?;
                db.require_scope(k, p)?;
                db.implement(k, req("repo")?, req("change_ref")?, opt("notes"), actor)?
            }
            "verify" => {
                let k = req("implementation_id")?;
                db.require_scope(k, p)?;
                db.verify(k, req("status")?, opt("notes"), actor)?
            }
            _ => return Err(invalid("invalid action")),
        },
        _ => return Err(invalid("unknown tool")),
    };
    if name == "mima_import"
        || (name == "mima_decision" && matches!(opt("action"), Some("review" | "add")))
    {
        refresh_saved(engine, db, &mut out)
    }
    out["ok"] = json!(true);
    if name == "mima_next" {
        return Ok(out);
    }
    if name != "mima_ask" {
        sanitize(&mut out);
    }
    Ok(evidence(out))
}
pub fn refresh_saved(engine: &mut Engine, db: &mut Mima, out: &mut Value) {
    let result = if let Some(id) = out["decision_id"].as_str() {
        engine.refresh_decision(db, id)
    } else if let Some(id) = out["report_id"].as_str() {
        engine.refresh_report(db, id)
    } else {
        return;
    };
    if let Err(e) = result {
        let warning = json!(format!(
            "Record saved. Vector update failed, retry reindex: {e}"
        ));
        if let Some(w) = out["warnings"].as_array_mut() {
            w.push(warning)
        } else {
            out["warnings"] = json!([warning])
        }
    }
}
pub fn failure(e: &Error) -> Value {
    let (exit, code) = match e {
        Error::RepoNotLinked { .. } => (3, "repo_not_linked"),
        Error::Missing(s) if s.starts_with("timeout:") => (3, "timeout"),
        Error::Missing(_) => (3, "not_found"),
        Error::Conflict(s) if s.starts_with("import needs confirmation") => {
            (4, "confirmation_required")
        }
        Error::Conflict(s) if s == "already_reviewed" => (4, "already_reviewed"),
        Error::PossibleReplacement { .. } => (4, "possible_replacement"),
        Error::Conflict(_) => (4, "conflict"),
        Error::Io(_) => (1, "os_error"),
        Error::Sql(_) => (1, "database_error"),
        _ => (1, "validation_error"),
    };
    let mut out =
        json!({"ok":false,"exit_code":exit,"error":{"code":code,"message":e.to_string()}});
    if let Error::PossibleReplacement { candidates, .. } = e {
        out["error"]["details"] = evidence(json!({"similar_active_decisions":candidates}));
    }
    if let Error::RepoNotLinked { root, suggested } = e {
        out["error"]["details"] = json!({"repo_root":root,"suggested_project":suggested})
    }
    sanitize(&mut out);
    out
}
fn error(id: &Value, code: i64, msg: &str) -> Value {
    json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":msg}})
}
pub fn handle(engine: &mut Engine, db: &mut Mima, m: &Value) -> Option<Value> {
    respond(m, |name, a| dispatch(engine, db, name, a, "mcp"))
}
fn respond(m: &Value, call: impl FnOnce(&str, &Value) -> Result<Value>) -> Option<Value> {
    let id = &m["id"];
    let p = &m["params"];
    if m["jsonrpc"] != "2.0"
        || !m["method"].is_string()
        || !(id.is_null() || id.is_string() || id.is_number())
    {
        return Some(error(&Value::Null, -32600, "Invalid request"));
    }
    m.get("id")?;
    let result = match m["method"].as_str()? {
        "initialize" => {
            json!({"protocolVersion":if p["protocolVersion"]=="2025-03-26"{"2025-03-26"}else{"2024-11-05"},"capabilities":{"tools":{}},"serverInfo":{"name":"mima-rs","version":env!("CARGO_PKG_VERSION")}})
        }
        "ping" => json!({}),
        "tools/list" => json!({"tools":tools()}),
        "tools/call" => {
            let name = p["name"].as_str().unwrap_or_default();
            let empty = json!({});
            let a = p.get("arguments").unwrap_or(&empty);
            let res = validate(name, a).and_then(|_| call(name, a));
            let failed = res.is_err();
            let v = res.unwrap_or_else(|e| failure(&e));
            json!({"content":[{"type":"text","text":v.to_string()}],"isError":failed})
        }
        _ => return Some(error(id, -32601, "Method not found")),
    };
    Some(json!({"jsonrpc":"2.0","id":id,"result":result}))
}
pub fn serve(path: &Path) -> Result<()> {
    serve_with("mcp", |write| {
        if write {
            Mima::open_writer(path)
        } else {
            Mima::open(path)
        }
    })
}
pub fn serve_with(actor: &str, open: impl Fn(bool) -> Result<Mima>) -> Result<()> {
    let mut engine = Engine::default();
    let mut out = std::io::stdout().lock();
    for line in std::io::stdin().lock().lines() {
        let reply = match serde_json::from_str(&line?) {
            Ok(m) => respond(&m, |name, a| {
                let mut db = open(!matches!(name, "mima_search" | "mima_next" | "mima_read"))?;
                dispatch(&mut engine, &mut db, name, a, actor)
            }),
            Err(_) => Some(error(&Value::Null, -32700, "Parse error")),
        };
        if let Some(v) = reply {
            writeln!(out, "{v}")?;
            out.flush()?
        }
    }
    Ok(())
}
