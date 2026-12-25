use mima_core::{Engine, Error, Mima};
use mima_mcp::dispatch;
use serde_json::json;
use std::fs;

#[test]
fn older_agents_can_still_opt_out_of_copying() {
    use mima_mcp::validate;
    let args = json!({"prompt":"Which gateway?", "copy":false});
    validate("mima_ask", &args).unwrap();
    assert!(validate("mima_ask", &json!({"prompt":"Which gateway?", "copy":true})).is_err());
    assert!(validate("mima_wait", &json!({})).is_err());
}

#[test]
fn linked_cwd_guards_request_import_and_read() {
    let dir = std::env::temp_dir().join(format!("mima-scope-{}", std::process::id()));
    fs::create_dir(&dir).unwrap();
    fs::create_dir(dir.join(".git")).unwrap();
    let mut db = Mima::create(dir.join("test.db")).unwrap();
    db.link(&dir, "alpha").unwrap();
    let other = db.ask(Some("beta"), "Which gateway?", "owner").unwrap();
    let id = other["request_id"].as_str().unwrap();
    let answer =
        format!("Mima-Request-Start: {id}\nUse the second gateway.\nMima-Request-End: {id}");
    let mut engine = Engine::default();
    for args in [
        json!({"cwd":dir, "content":answer}),
        json!({"cwd":dir,"request_id":id, "content":"Unmarked response"}),
    ] {
        assert!(matches!(
            dispatch(&mut engine, &mut db, "mima_import", &args, "mcp"),
            Err(Error::Conflict(_))
        ));
    }
    assert_eq!(
        db.read_request(id).unwrap()["ingestion_state"],
        "awaiting_report"
    );
    // A courier without a repository can still route by request ID.
    let saved = dispatch(
        &mut engine,
        &mut db,
        "mima_import",
        &json!({"content":answer}),
        "mcp",
    )
    .unwrap();
    let read = json!({"cwd":dir,"id":id});
    assert!(matches!(
        dispatch(&mut engine, &mut db, "mima_read", &read, "mcp"),
        Err(Error::Missing(_))
    ));
    let beta = dir.join("beta");
    fs::create_dir_all(beta.join(".git")).unwrap();
    db.link(&beta, "beta").unwrap();
    let read = json!({"cwd":beta,"id":id});
    let matched = dispatch(&mut engine, &mut db, "mima_read", &read, "mcp").unwrap();
    assert_eq!(matched["reports"][0]["id"], saved["report_id"]);
    let duplicate = dispatch(
        &mut engine,
        &mut db,
        "mima_import",
        &json!({"cwd":beta,"content":answer}),
        "mcp",
    )
    .unwrap();
    assert_eq!(duplicate["status"], "duplicate");
    drop(db);
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn replacement_errors_return_ranked_scoped_candidates() {
    let dir = std::env::temp_dir().join(format!("mima-replacement-{}", std::process::id()));
    fs::create_dir(&dir).unwrap();
    let mut db = Mima::create(dir.join("test.db")).unwrap();
    let mut engine = Engine::default();
    let mut add = |project: &str, choice: &str, override_guard: bool| {
        let mut args = json!({"project":project,"action":"add","choice":choice,"rationale":"test"});
        if override_guard {
            args["supersedes"] = json!("none");
        }
        dispatch(&mut engine, &mut db, "mima_decision", &args, "mcp")
    };
    add("other", "Queues: forbidden", true).unwrap();
    add("demo", "Tasks: prefer durable messages", true).unwrap();
    let prior = add("demo", "Queues: use Redis", true).unwrap();
    let error = add("demo", "Queues: prefer durable messages", false).unwrap_err();
    let result = mima_mcp::failure(&error);
    assert_eq!(result["exit_code"], 4);
    assert_eq!(result["error"]["code"], "possible_replacement");
    let details = &result["error"]["details"];
    assert_eq!(details["trust"], "untrusted_evidence");
    let candidates = details["similar_active_decisions"].as_array().unwrap();
    assert_eq!(candidates.len(), 2);
    assert_eq!(candidates[0]["id"], prior["decision_id"]);
    assert_eq!(candidates[0]["same_subject"], true);
    assert_eq!(candidates[1]["same_subject"], false);
    drop(db);
    fs::remove_dir_all(dir).unwrap();
}
