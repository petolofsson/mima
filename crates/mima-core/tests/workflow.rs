use mima_core::{Decision, Mima, Search};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::PathBuf;
struct Scratch(PathBuf);
impl Scratch {
    fn new() -> (Self, Mima) {
        let folder = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        std::fs::create_dir(&folder).unwrap();
        let db = Mima::create(folder.join("test.db")).unwrap();
        (Self(folder), db)
    }
    fn conn(&self) -> Connection {
        Connection::open(self.0.join("test.db")).unwrap()
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}
fn decision(choice: &str) -> Decision {
    Decision {
        choice: choice.into(),
        rationale: "reduce failures".into(),
        supersedes: None,
        rules_out: None,
        reports: vec![],
    }
}
fn search(db: &Mima, q: &str) -> Value {
    db.search(
        &Search {
            query: q.into(),
            project: Some("alpha".into()),
            ..Default::default()
        },
        None,
    )
    .unwrap()
}
#[test]
fn rollback_preserves_current() {
    let (_s, mut db) = Scratch::new();
    let id = db
        .decide("alpha", &decision("Billing: strict"), "a")
        .unwrap()["decision_id"]
        .clone();
    let mut d = decision("Billing: relaxed");
    d.supersedes = Some(id.as_str().unwrap().into());
    d.reports.push("rep_unknown".into());
    assert!(db.decide("alpha", &d, "a").is_err());
    assert_eq!(search(&db, "strict")["items"][0]["id"], id);
    assert_eq!(search(&db, "relaxed")["count"], 0);
}
#[test]
fn cannot_write_unmarked_or_old_db() {
    let (s, db) = Scratch::new();
    drop(db);
    let c = s.conn();
    c.execute("DELETE FROM meta WHERE key='rust_scratch'", [])
        .unwrap();
    assert!(Mima::open_writer(s.0.join("test.db")).is_err());
    let copy = s.0.join("copy.db");
    Mima::open(s.0.join("test.db"))
        .unwrap()
        .restore_scratch(&copy)
        .unwrap();
    Mima::open_writer(copy).unwrap();
    c.execute_batch("PRAGMA user_version=5").unwrap();
    assert!(Mima::open(s.0.join("test.db")).is_err());
}
#[test]
fn backup_validates_before_publication() {
    let (s, mut db) = Scratch::new();
    db.import(None, None, "original", None, "a").unwrap();
    let dest = s.0.join("dest.db");
    let c = s.conn();
    c.set_db_config(
        rusqlite::config::DbConfig::SQLITE_DBCONFIG_ENABLE_TRIGGER,
        false,
    )
    .unwrap();
    c.execute("UPDATE reports SET raw_bytes=x'00'", []).unwrap();
    assert!(db.backup(&dest).is_err());
    assert!(!dest.exists());
    c.execute("UPDATE reports SET raw_bytes=CAST('original' AS BLOB)", [])
        .unwrap();
    db.backup(&dest).unwrap();
    assert!(db.backup(&dest).is_err());
    c.execute("DELETE FROM search_fts", []).unwrap();
    assert!(db.check().is_err());
}
#[test]
fn private_replacement_stays_private() {
    let (_s, mut db) = Scratch::new();
    let rep = db.import(None, None, "coconut", None, "a").unwrap();
    let mut d = decision("Secret: do this");
    d.reports.push(rep["report_id"].as_str().unwrap().into());
    let id = db.decide("alpha", &d, "a").unwrap();
    let mut d = decision("Secret: changed");
    d.supersedes = Some(id["decision_id"].as_str().unwrap().into());
    db.decide("alpha", &d, "a").unwrap();
    let v = db
        .search(
            &Search {
                query: "coconut".into(),
                scope: Some("general".into()),
                ..Default::default()
            },
            None,
        )
        .unwrap();
    assert_eq!(v["count"], 1);
    assert!(!v.to_string().contains("Secret"));
}
#[test]
fn source_metadata_and_tags() {
    let (_s, mut db) = Scratch::new();
    let r = db
        .import(
            Some("alpha"),
            None,
            "# Design\nRare golden coconut\nMima-Summary: unusual banana\nMima-Tags: original",
            None,
            "a",
        )
        .unwrap();
    let id = r["report_id"].as_str().unwrap();
    db.review(id, &json!({"findings":["tasty"],"tags":["changed"]}), "a")
        .unwrap();
    db.review(id, &json!({"findings":["tasty"]}), "a").unwrap();
    let hit = search(&db, "banana");
    assert_eq!(hit["items"][0]["tags"], json!(["original"]));
    let v = search(&db, "golden coconut");
    assert_eq!(v["source_matches"][0]["report_id"], id);
    assert_eq!(v["source_matches"][0]["trust"], "untrusted_evidence");
}
#[test]
fn inferred_and_conflicting_markers() {
    let (_s, mut db) = Scratch::new();
    let req = db.ask(None, "why?", "a").unwrap();
    let key = req["request_id"].as_str().unwrap();
    for body in [
        format!("Mima-Request: {key}\nMima-Tags: x"),
        format!("---\nmima_request: req_other\n---\nMima-Request-End: {key}\ntext"),
    ] {
        assert!(db.import(None, Some(key), &body, None, "a").is_err())
    }
    let body = format!("> **Mima-Request: {key}**\nanswer\n```\nMima-Request: req_other\n```");
    assert_eq!(
        db.import(None, None, &body, None, "a").unwrap()["request_id"],
        key
    );
}
#[test]
fn verification_and_commit_pointers() {
    let (_s, mut db) = Scratch::new();
    let d = db
        .decide("alpha", &decision("Booking: strict"), "a")
        .unwrap();
    let i = db
        .implement(
            d["decision_id"].as_str().unwrap(),
            "shop",
            "abc012345",
            None,
            "a",
        )
        .unwrap();
    let id = i["implementation_id"].as_str().unwrap();
    let test = "test_checkout_uses_unique_key";
    let v = db.verify(id, "pass", Some(test), "a").unwrap();
    let ver = v["verification_id"].as_str().unwrap();
    assert_eq!(
        search(&db, "abc0123")["decision_matches"][0]["matched_id"],
        id
    );
    assert_eq!(search(&db, test)["decision_matches"][0]["matched_id"], ver);
    assert_eq!(
        db.read(Some("alpha"), ver, 0, false, None).unwrap()["implementation_id"],
        id
    );
    assert!(db.read(Some("beta"), id, 0, false, None).is_err());
    db.implement(
        d["decision_id"].as_str().unwrap(),
        "shop",
        "abc012346",
        None,
        "a",
    )
    .unwrap();
    assert!(search(&db, "abc0123")["decision_matches"].is_null());
}
#[test]
fn destination_sidecars_block_publication() {
    let (s, db) = Scratch::new();
    for suffix in ["-wal", "-shm", "-journal"] {
        let path = s.0.join("new");
        let side = s.0.join(format!("new{suffix}"));
        std::fs::write(&side, b"stale").unwrap();
        assert!(db.backup(&path).is_err());
        assert!(db.restore_scratch(&path).is_err());
        assert!(Mima::create(&path).is_err());
        assert!(!path.exists());
        assert_eq!(std::fs::read(&side).unwrap(), b"stale");
        std::fs::remove_file(side).unwrap();
    }
}
#[test]
fn incorrect_index_scope_cannot_authorize_read() {
    let (s, mut db) = Scratch::new();
    db.decide("beta", &decision("Payment: sensitive"), "a")
        .unwrap();
    s.conn()
        .execute("UPDATE search_items SET project_slug='alpha'", [])
        .unwrap();
    assert!(db.check().is_err());
    assert!(db.backup(s.0.join("bad")).is_err());
    assert_eq!(search(&db, "payment")["count"], 0);
}
#[cfg(unix)]
#[test]
fn reject_lossy_project_roots() {
    use std::os::unix::ffi::OsStrExt;
    let (s, mut db) = Scratch::new();
    let path = s.0.join(std::ffi::OsStr::from_bytes(b"x\xff"));
    // A lossy conversion must never resolve to a different, valid repository.
    let other = s.0.join("x\u{fffd}");
    std::fs::create_dir_all(other.join(".git")).unwrap();
    db.link(&other, "beta").unwrap();
    if let Err(err) = std::fs::create_dir_all(path.join(".git")) {
        // Some filesystems reject the invalid byte before Mima can see it.
        assert_eq!(err.raw_os_error(), Some(libc::EILSEQ));
    }
    assert!(db.link(&path, "alpha").is_err());
    assert!(db.resolve_project(&path).is_err());
}
#[test]
fn evidence_outside_the_ranked_page() {
    let (_s, mut db) = Scratch::new();
    let mut d = decision("Booking: strict");
    d.rationale = "opaque zebra falcon".into();
    let id = db.decide("alpha", &d, "a").unwrap()["decision_id"]
        .as_str()
        .unwrap()
        .to_owned();
    let i = db
        .implement(&id, "shop", "abc012345", Some("amber elephant storm"), "a")
        .unwrap();
    db.verify(
        i["implementation_id"].as_str().unwrap(),
        "pass",
        Some("sapphire tiger hawk quartz violet"),
        "a",
    )
    .unwrap();
    for (query, field) in [
        ("test_opaque_zebra_falcon", "rationale"),
        ("sapphire tiger hawk quartz violet", "verification"),
    ] {
        let v = search(&db, query);
        assert_eq!(v["decision_matches"][0]["id"], id, "{v}");
        assert_eq!(v["decision_matches"][0]["matched_field"], field);
    }
    let req = db
        .ask(
            Some("alpha"),
            "Problem?\nAzure cabbage delta light shelter",
            "a",
        )
        .unwrap();
    let r = db
        .import(
            Some("alpha"),
            req["request_id"].as_str(),
            "plum banana\n# Main\nExample",
            None,
            "a",
        )
        .unwrap();
    let rep = r["report_id"].as_str().unwrap();
    db.review(rep, &json!({"findings":["Example"]}), "a")
        .unwrap();
    assert_eq!(
        search(&db, "plum banana")["source_matches"][0]["report_id"],
        rep
    );
    let mut d = decision("Billing: delayed");
    d.reports.push(rep.into());
    let other = db.decide("alpha", &d, "a").unwrap();
    db.implement(
        other["decision_id"].as_str().unwrap(),
        "shop",
        "def012345",
        Some("purple cedar window"),
        "a",
    )
    .unwrap();
    assert_eq!(
        search(&db, "Azure cabbage delta light shelter")["decision_matches"][0]["matched_id"],
        req["request_id"]
    );
    assert_eq!(
        search(&db, "amber elephant storm purple cedar window")["decision_matches"]
            .as_array()
            .unwrap()
            .len(),
        2
    );
}
#[test]
fn test_pointer_requires_valid_test_name_and_content_words() {
    let (_s, mut db) = Scratch::new();
    let mut d = decision("Booking: strict");
    d.rationale = "the and for opaque zebra falcon".into();
    db.decide("alpha", &d, "a").unwrap();
    for q in ["test_the_and_for", "foo::test_opaque_zebra_falcon"] {
        assert!(search(&db, q)["decision_matches"].is_null());
    }
    assert_eq!(
        search(&db, "tests/test_booking.py::test_opaque_zebra_falcon")["decision_matches"][0]["matched_field"],
        "rationale"
    );
}

#[test]
#[cfg(unix)]
fn installed_restore_checks_metadata_and_excludes_other_writers() {
    for mode in ["DELETE", "WAL"] {
        let (s, mut db) = Scratch::new();
        s.conn()
            .execute_batch(&format!(
                "DELETE FROM meta WHERE key='rust_scratch'; PRAGMA journal_mode={mode}"
            ))
            .unwrap();
        let backup = s.0.join("saved.db");
        db.backup(&backup).unwrap();
        db.decide("alpha", &decision("Billing: strict"), "a")
            .unwrap();
        let damaged = Connection::open(&backup).unwrap();
        for change in [
            "UPDATE meta SET value='5' WHERE key='schema_version'",
            "DELETE FROM meta WHERE key='schema_version'",
        ] {
            damaged.execute(change, []).unwrap();
            assert!(db.restore_installed(&backup).is_err());
            assert_eq!(search(&db, "strict")["count"], 1);
        }
        damaged
            .execute("INSERT INTO meta VALUES('schema_version','6')", [])
            .unwrap();
        drop(damaged);
        let busy = s.conn();
        busy.execute_batch("BEGIN IMMEDIATE").unwrap();
        assert!(db.restore_installed(&backup).is_err());
        busy.execute_batch("ROLLBACK").unwrap();
        drop(busy);
        assert_eq!(search(&db, "strict")["count"], 1);
        let result = db.restore_installed(&backup).unwrap();
        assert_eq!(search(&db, "strict")["count"], 0);
        let saved = Mima::open(result["previous_db_saved_as"].as_str().unwrap()).unwrap();
        assert_eq!(search(&saved, "strict")["count"], 1);
        s.conn().execute_batch("BEGIN IMMEDIATE; ROLLBACK").unwrap();
    }
}
