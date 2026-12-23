use mima_core::{Decision, Mima};
use rusqlite::Connection;
use serde_json::json;
struct Scratch(std::path::PathBuf);
impl Scratch {
    fn new() -> (Self, Mima) {
        let dir = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        std::fs::create_dir(&dir).unwrap();
        let db = Mima::create(dir.join("library.db")).unwrap();
        (Self(dir), db)
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}
fn decide(db: &mut Mima, previous: Option<String>) -> String {
    let choice = if previous.is_some() {
        "Network: use <cached> results"
    } else {
        "Network: fetch fresh results"
    };
    db.decide(
        "shop",
        &Decision {
            choice: choice.into(),
            rationale: "measure latency".into(),
            supersedes: previous,
            reports: vec![],
            rules_out: None,
        },
        "owner",
    )
    .unwrap()["decision_id"]
        .as_str()
        .unwrap()
        .to_owned()
}

#[test]
fn overview_prioritizes_work_and_respects_scope() {
    let (scratch, mut db) = Scratch::new();
    let old = decide(&mut db, None);
    let key = decide(&mut db, Some(old.clone()));
    let imp = db.implement(&key, "shop", "abc", None, "owner").unwrap();
    let id = imp["implementation_id"].as_str().unwrap();
    db.verify(id, "partial", None, "owner").unwrap();
    let compact = db.next("shop", true).unwrap();
    assert_eq!(compact["next"]["action"], "read");
    assert_eq!(compact["next"]["id"], key);
    assert_eq!(compact["active_decisions"], 1);
    assert_eq!(compact["search_terms"], json!(["network"]));
    let full = db.next("shop", false).unwrap();
    assert_eq!(full["decisions"][0]["replaced_by"]["id"], key);
    let imp2 = db.implement(&key, "shop", "def", None, "owner").unwrap();
    let id2 = imp2["implementation_id"].as_str().unwrap();
    let compact = db.next("shop", true).unwrap();
    assert_eq!(compact["next"]["id"], id2);
    assert_eq!(compact["alerts"], json!({}));
    let conn = Connection::open(scratch.0.join("library.db")).unwrap();
    conn.execute(
        "UPDATE implementations SET created_at='2001-01-01T00:00:00Z' WHERE id=?",
        [id2],
    )
    .unwrap();
    assert_eq!(
        db.next("shop", true).unwrap()["alerts"]["aging_unverified_implementation"]["count"],
        1
    );
    db.import(None, None, "# Notes\nResearch", None, "owner")
        .unwrap();
    assert_eq!(db.pending_scope(None, true, "30m").unwrap()["count"], 1);
    assert_eq!(
        db.pending_scope(Some("shop"), false, "1d").unwrap()["count"],
        0
    );
    assert_eq!(
        db.overview(None, true, true, false).unwrap()["unreviewed"][0]["scope"],
        "general"
    );
    assert_eq!(
        db.overview(None, false, false, false).unwrap()["next"]["action"],
        "review_report"
    );
    assert!(db.pending_scope(Some("shop"), true, "4h").is_err());
    assert!(db.pending_scope(None, false, "NaN").is_err());
    let trace = db.trace(Some(&key), None, "mermaid").unwrap();
    assert_eq!(trace["chains"][0]["decisions"][0]["id"], old);
    assert!(
        trace["mermaid"]
            .as_str()
            .unwrap()
            .contains("&lt;cached&gt;")
    );
    assert!(
        db.trace(Some(&old), None, "text").unwrap()["text"]
            .as_str()
            .unwrap()
            .contains("▼ superseded by")
    );
}

#[test]
#[cfg(unix)]
fn proof_is_scoped_to_the_check() {
    let (scratch, mut db) = Scratch::new();
    let key = decide(&mut db, None);
    let imp = db
        .implement_with_command(
            &key,
            "shop",
            "abc",
            None,
            "owner",
            Some("printf 'ok<!-- hidden -->'"),
        )
        .unwrap();
    let id = imp["implementation_id"].as_str().unwrap();
    let pass = db.run_check(id, None, None, "owner").unwrap();
    assert_eq!(pass["status"], "pass");
    assert_eq!(pass["proof"]["output_tail"], "ok[removed HTML comment]");
    let fail = db
        .run_check(id, Some("echo oops >&2; exit 7"), None, "owner")
        .unwrap();
    assert_eq!(fail["status"], "fail");
    assert_eq!(fail["proof"]["exit_code"], 7);
    let check = db
        .read(
            Some("shop"),
            fail["verification_id"].as_str().unwrap(),
            0,
            false,
            None,
        )
        .unwrap();
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(check["proof_json"].as_str().unwrap()).unwrap(),
        fail["proof"]
    );
    let record = db.read(Some("shop"), id, 0, false, None).unwrap();
    assert!(record["verifications"][1].get("proof").is_none());
    let current = db.read_decision("shop", &key).unwrap();
    assert_eq!(
        current["implementations"][0]["verifications"][1]["proof"]["trust"],
        "untrusted_evidence"
    );
    let mut readonly = Mima::open(scratch.0.join("library.db")).unwrap();
    let marker = scratch.0.join("side-effect");
    let command = format!("touch '{}'", marker.display());
    assert!(
        readonly
            .run_check(id, Some(&command), None, "owner")
            .is_err()
    );
    assert!(!marker.exists());
}
