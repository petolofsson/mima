use mima_core::{Error, Mima};
use serde_json::json;
use std::{fs, path::PathBuf, process::Command};

struct Scratch(PathBuf);
impl Scratch {
    fn new() -> Self {
        let dir = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        fs::create_dir(&dir).unwrap();
        Self(dir)
    }
    fn library(&self) -> Mima {
        Mima::create(self.0.join("capture.db")).unwrap()
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn drafts_duplicates_and_raw_bytes() {
    let scratch = Scratch::new();
    let mut db = scratch.library();
    let ask = db
        .ask(Some("test"), "Why use two replicas?\n", "agent")
        .unwrap();
    let id = ask["request_id"].as_str().unwrap();
    assert_eq!(
        db.read_request(id).unwrap()["paste_ready_prompt"],
        ask["paste_ready_prompt"]
    );
    assert!(matches!(
        db.capture(
            None,
            None,
            ask["paste_ready_prompt"].as_str(),
            None,
            false,
            true,
            "agent"
        ),
        Err(Error::Conflict(_))
    ));
    let mut answer=format!("---\nmima_request: '{id}'\n---\n# Cost tradeoffs ###\nKeep copies.\n## Details\n> **Mima-Summary:** More resilient.\n- Mima-Tags: Replica Count; storage, storage\n# Next\n").into_bytes();
    answer.push(255);
    let capture = |db: &mut Mima| {
        db.capture_bytes(
            None,
            None,
            Some(&answer),
            "/tmp/example.md",
            None,
            false,
            false,
            "agent",
        )
        .unwrap()
    };
    let report = capture(&mut db);
    let key = report["report_id"].as_str().unwrap();
    assert_eq!(report["target"]["matched_by"], "marker");
    assert_eq!(capture(&mut db)["status"], "duplicate");
    let section = db.read_report(key, 0, false, Some("TRADE")).unwrap();
    assert_eq!(section["section"], "# Cost tradeoffs");
    assert_eq!(section["source_filename"], "example.md");
    assert_eq!(section["tags"], json!(["replica-count", "storage"]));
    assert_eq!(section["summary"], "More resilient.");
    assert_eq!(section["summary_source"], "answer");
    assert!(!section["content"].as_str().unwrap().contains("# Next"));
    use base64::{Engine as _, engine::general_purpose::STANDARD};
    assert_eq!(
        db.raw_report(key).unwrap()["raw_base64"],
        STANDARD.encode(answer)
    );
    let draft = db
        .review_with(key, &json!({"summary":"Draft"}), "courier", true)
        .unwrap();
    assert!(draft["reviewed_by"].is_null());
    assert_eq!(draft["digest"]["draft"], true);
    let review = db
        .review(
            key,
            &json!({"findings":[" reviewed "],"citations":["x","x"]}),
            "reviewer",
        )
        .unwrap();
    assert_eq!(review["digest"]["citations"], json!(["x"]));
    assert!(matches!(
        db.review_with(key, &json!({}), "courier", true),
        Err(Error::Conflict(_))
    ));
    assert_eq!(db.raw_report(key).unwrap()["reviewed_by"], "reviewer");
    assert_eq!(
        db.wait(Some(id), 1, "agent").unwrap()["status"],
        "already_imported"
    );
    let another = db
        .capture(
            None,
            Some(id),
            Some("An independent reply."),
            None,
            false,
            true,
            "agent",
        )
        .unwrap();
    assert_eq!(another["earlier_reports"], json!([key]));
}

#[test]
fn isolated_clipboard() {
    if std::env::var_os("CAPTURE_FIXTURE").is_none() {
        let scratch = Scratch::new();
        let dir = &scratch.0;
        fs::create_dir_all(dir.join(".config/mima")).unwrap();
        fs::write(dir.join(".config/mima/previous-name"), "older").unwrap();
        use std::os::unix::fs::PermissionsExt;
        for (tool, script) in [
            ("wl-paste", "/usr/bin/touch \"$HOME/unwanted\""),
            ("xclip", "exit 0"),
            ("xsel", "/bin/cat \"$HOME/answer\""),
            ("wl-copy", "/bin/cat > \"$HOME/prompt\""),
        ] {
            let path = dir.join(tool);
            fs::write(&path, format!("#!/bin/sh\n{script}\n")).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        }
        assert!(
            Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "isolated_clipboard"])
                .env("CAPTURE_FIXTURE", "1")
                .env("PATH", dir)
                .env("HOME", dir)
                .env("MIMA_NO_LISTEN", "1")
                .env("XDG_SESSION_TYPE", "wayland")
                .env("XDG_CURRENT_DESKTOP", "ubuntu:GNOME")
                .current_dir(dir)
                .status()
                .unwrap()
                .success()
        );
        return;
    }
    let mut db = Mima::create("isolated.db").unwrap();
    let req = db
        .ask_with(None, "Choose architecture", Some("Question"), true, "agent")
        .unwrap();
    assert_eq!(req["listening"], false);
    assert_eq!(
        req["paste_ready_prompt"],
        fs::read_to_string("prompt").unwrap()
    );
    let key = req["request_id"].as_str().unwrap();
    fs::write(
        "answer",
        format!("> **Older—Request-Start:** {key}\nUse a single process."),
    )
    .unwrap();
    let result = db.wait(Some(key), 2, "agent").unwrap();
    assert_eq!(result["status"], "imported");
    assert_eq!(result["looks_cut_off"], true);
    assert!(!std::path::Path::new("unwanted").exists());
    let req = db.ask(None, "More questions", "agent").unwrap();
    let key = req["request_id"].as_str().unwrap();
    fs::write(
        "answer",
        format!("~~~\nMima-Request: {key}\n~~~\nMore evidence."),
    )
    .unwrap();
    let result = db.listen("agent").unwrap();
    assert_eq!(result["imported"].as_array().unwrap().len(), 1);
}

#[test]
fn scoped_inference_confirmation_and_paging() {
    let scratch = Scratch::new();
    let mut db = scratch.library();
    fs::create_dir(scratch.0.join(".git")).unwrap();
    db.link(&scratch.0, "library").unwrap();
    let req = db
        .ask(Some("library"), "Which fields are needed?", "author")
        .unwrap();
    db.ask(Some("other"), "Different project", "author")
        .unwrap();
    let answer = "é".repeat(10_001);
    let capture = |db: &mut Mima, yes| {
        db.capture_at(
            &scratch.0,
            None,
            None,
            Some(&answer),
            None,
            false,
            yes,
            "agent",
        )
    };
    assert!(matches!(capture(&mut db, false), Err(Error::Conflict(_))));
    assert_eq!(
        db.read_request(req["request_id"].as_str().unwrap())
            .unwrap()["ingestion_state"],
        "awaiting_report"
    );
    let result = capture(&mut db, true).unwrap();
    assert_eq!(result["request_id"], req["request_id"]);
    assert_eq!(result["target"]["matched_by"], "only_waiting_request");
    let key = result["report_id"].as_str().unwrap();
    let first = db.read_report(key, 0, false, None).unwrap();
    assert_eq!(
        first["outline"][1],
        json!({"heading":"Part 2","offset":2500})
    );
    assert_eq!(first["next_offset"], 10_000);
    assert_eq!(
        db.read_report(key, 10_000, false, None).unwrap()["content"],
        "é"
    );
    let other = db
        .capture(
            None,
            None,
            Some("Another report"),
            None,
            true,
            true,
            "agent",
        )
        .unwrap();
    assert_eq!(other["project_slug"], "other");
}
