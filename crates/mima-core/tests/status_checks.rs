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
    assert_eq!(full["next"], compact["next"]);
    assert_eq!(full["decisions"][0]["replaced_by"]["id"], key);
    let imp2 = db.implement(&key, "shop", "def", None, "owner").unwrap();
    let id2 = imp2["implementation_id"].as_str().unwrap();
    let compact = db.next("shop", true).unwrap();
    assert_eq!(compact["next"]["id"], id2);
    assert_eq!(db.next("shop", false).unwrap()["next"], compact["next"]);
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
fn next_reviews_failed_then_partial_checks_until_they_pass() {
    let (_scratch, mut db) = Scratch::new();
    let first = decide(&mut db, None);
    let second = decide(&mut db, Some("none".into()));
    let first_impl = db.implement(&first, "shop", "abc", None, "owner").unwrap();
    let second_impl = db.implement(&second, "shop", "def", None, "owner").unwrap();
    let first_id = first_impl["implementation_id"].as_str().unwrap();
    let second_id = second_impl["implementation_id"].as_str().unwrap();
    db.verify(first_id, "partial", None, "owner").unwrap();
    for compact in [false, true] {
        let next = &db.next("shop", compact).unwrap()["next"];
        assert_eq!(next["action"], "verify_implementation");
        assert_eq!(next["id"], second_id);
    }
    for (implementation, status, expected) in [
        (second_id, "fail", Some(&second)),
        (second_id, "pass", Some(&first)),
        (first_id, "pass", None),
    ] {
        db.verify(implementation, status, None, "owner").unwrap();
        let full = db.next("shop", false).unwrap();
        let compact = db.next("shop", true).unwrap();
        assert_eq!(full["next"], compact["next"]);
        assert_eq!(full["decisions"].as_array().unwrap().len(), 2);
        assert!(compact.get("decisions").is_none());
        if let Some(id) = expected {
            assert_eq!(full["next"]["action"], "read");
            assert_eq!(full["next"]["id"], *id);
        } else {
            assert_eq!(full["next"]["action"], "ask");
            assert_eq!(compact["alerts"], json!({}));
        }
    }
}

#[test]
fn next_ignores_checks_outside_the_active_decisions_in_scope() {
    let (_scratch, mut db) = Scratch::new();
    let old = decide(&mut db, None);
    let imp = db.implement(&old, "shop", "abc", None, "owner").unwrap();
    db.verify(
        imp["implementation_id"].as_str().unwrap(),
        "fail",
        None,
        "owner",
    )
    .unwrap();
    assert_eq!(
        db.overview(None, false, false, false).unwrap()["next"]["id"],
        old
    );
    assert_eq!(
        db.overview(None, true, false, false).unwrap()["next"]["action"],
        "ask"
    );
    let current = decide(&mut db, Some(old));
    let imp = db
        .implement(&current, "shop", "def", None, "owner")
        .unwrap();
    db.verify(
        imp["implementation_id"].as_str().unwrap(),
        "pass",
        None,
        "owner",
    )
    .unwrap();
    for compact in [false, true] {
        assert_eq!(db.next("shop", compact).unwrap()["next"]["action"], "ask");
    }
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

#[test]
fn overview_keeps_interleaved_replacements_distinct_across_updates() {
    let (_scratch, mut db) = Scratch::new();
    let a = decide(&mut db, None);
    let b = decide(&mut db, Some("none".into()));
    let a2 = decide(&mut db, Some(a.clone()));
    let b2 = decide(&mut db, Some(b.clone()));
    for round in 0..2 {
        let current = if round == 0 {
            a2.clone()
        } else {
            decide(&mut db, Some(a2.clone()))
        };
        let full = db.next("shop", false).unwrap();
        let rows = full["decisions"].as_array().unwrap();
        let replacement =
            |id: &str| &rows.iter().find(|r| r["id"] == id).unwrap()["replaced_by"]["id"];
        assert_eq!(replacement(&a), &current);
        assert_eq!(replacement(&b), &b2);
        if current != a2 {
            assert_eq!(replacement(&a2), &current);
        }
        assert_eq!(db.next("shop", true).unwrap()["active_decisions"], 2);
    }
}

#[test]
fn overview_preserves_first_replacement_error_before_later_malformed_row() {
    for missing_link in [false, true] {
        let (scratch, mut db) = Scratch::new();
        let first = decide(&mut db, None);
        let middle = decide(&mut db, Some(first));
        decide(&mut db, Some(middle.clone()));
        let conn = Connection::open(scratch.0.join("library.db")).unwrap();
        conn.execute_batch("DROP TRIGGER trg_decisions_record_immutable")
            .unwrap();
        conn.execute("UPDATE decisions SET choice=x'ff' WHERE id=?", [middle])
            .unwrap();
        if missing_link {
            conn.execute_batch(
                "ALTER TABLE decisions RENAME COLUMN supersedes_decision_id TO lost",
            )
            .unwrap();
        }
        for compact in [false, true] {
            let error = db.next("shop", compact).unwrap_err().to_string();
            let expected = if missing_link {
                "no such column: supersedes_decision_id"
            } else {
                "Invalid column type Blob at index: 1, name: choice"
            };
            assert!(error.contains(expected), "{error}");
        }
    }
}
