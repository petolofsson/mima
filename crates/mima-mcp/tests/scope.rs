use mima_core::{Engine, Error, Mima};
use mima_mcp::dispatch;
use serde_json::json;
use std::fs;

#[test]
fn linked_cwd_guards_request_import_and_wait() {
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
    let wait = json!({"cwd":dir,"request_id":id,"timeout":1});
    assert!(matches!(
        dispatch(&mut engine, &mut db, "mima_wait", &wait, "mcp"),
        Err(Error::Missing(_))
    ));
    let beta = dir.join("beta");
    fs::create_dir_all(beta.join(".git")).unwrap();
    db.link(&beta, "beta").unwrap();
    let wait = json!({"cwd":beta,"request_id":id,"timeout":1});
    let matched = dispatch(&mut engine, &mut db, "mima_wait", &wait, "mcp").unwrap();
    assert_eq!(matched["report_id"], saved["report_id"]);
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
