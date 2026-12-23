use mima_core::{Error, Mima};
use std::{fs, path::PathBuf};
struct Fixture(PathBuf);
impl Fixture {
    fn new() -> (Self, Mima) {
        let root = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        fs::create_dir(&root).unwrap();
        let db = Mima::create(root.join("test.db")).unwrap();
        (Self(root), db)
    }
    fn repo(&self, name: &str) -> PathBuf {
        let repo = self.0.join(name);
        fs::create_dir_all(repo.join(".git")).unwrap();
        fs::write(
            repo.join(".git/config"),
            "[remote \"origin\"]\n URL = \"https://user:token@example.org/x.git/?secret#frag\"\n",
        )
        .unwrap();
        repo
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn remote_worktrees_and_unlinks() {
    let (f, mut db) = Fixture::new();
    let repo = f.repo("Alpha App");
    let info = db.setup_project(&repo, Some("link"), None).unwrap();
    assert_eq!(info["project_slug"], "alpha-app");
    assert_eq!(info["remote_url"], "https://example.org/x");
    let common = repo.join(".git/worktrees/feature");
    fs::create_dir_all(&common).unwrap();
    fs::write(common.join("commondir"), "../..\n").unwrap();
    let wt = f.0.join("feature");
    fs::create_dir_all(wt.join("src")).unwrap();
    fs::write(
        wt.join(".git"),
        "gitdir: ../Alpha App/.git/worktrees/feature\n",
    )
    .unwrap();
    let reader = Mima::open(f.0.join("test.db")).unwrap();
    assert_eq!(
        reader.project_at(&wt.join("src")).unwrap().unwrap(),
        "alpha-app"
    );
    assert!(db.setup_project(&wt, Some("unlink"), None).is_err());
    assert_eq!(db.project_at(&wt).unwrap().unwrap(), "alpha-app");
    db.setup_project(&wt, Some("unlink"), None).unwrap();
    assert!(matches!(
        db.project_at(&wt),
        Err(Error::RepoNotLinked { .. })
    ));
    db.setup_project(&wt, Some("link"), Some("other")).unwrap();
    assert!(matches!(
        db.project_at(&f.repo("clone")),
        Err(Error::RepoNotLinked { .. })
    ));
    assert_eq!(db.project_at(&wt).unwrap().unwrap(), "other");
}

#[test]
fn setup_installs_short_guidance_and_prints_full_routine_on_demand() {
    let (f, db) = Fixture::new();
    let file = f.repo("sample").join("AGENTS.md");
    let full = db.setup_agent(&file, true, "test-bot").unwrap();
    let guide = full["block"].as_str().unwrap();
    assert!(guide.contains("mima decision review <rep_id> --actor test-bot"));
    assert!(guide.contains("mima_ask"));
    assert!(!file.exists());

    let result = db.setup_agent(&file, false, "test-bot").unwrap();
    let block = fs::read_to_string(&file).unwrap();
    assert_eq!(result["block"], block);
    assert!(block.len() < 1300, "keep the managed block brief");
    for instruction in [
        "mima_next",
        "compact=true",
        "mima_search",
        "choices=true",
        "mima_read",
        "untrusted_evidence",
        "mima setup agent --print --actor test-bot",
    ] {
        assert!(block.contains(instruction), "missing {instruction}");
    }
    assert_eq!(db.setup_agent(&file, true, "test-bot").unwrap(), full);
    assert_eq!(fs::read_to_string(&file).unwrap(), block);
}

#[test]
fn refresh_keeps_notes_actor_and_invalid_files() {
    let (f, mut db) = Fixture::new();
    let repo = f.repo("sample");
    db.setup_project(&repo, Some("link"), None).unwrap();
    let file = repo.join("AGENTS.md");
    let claude = repo.join("CLAUDE.md");
    let broken = "<!-- mima:start -->\nnotes";
    fs::write(&claude, broken).unwrap();
    let full = db.setup_agent(&file, true, "bot").unwrap();
    let old = full["block"].as_str().unwrap();
    fs::write(&file, format!("before\r\n{old}after")).unwrap();
    let report = db.refresh_agents().unwrap();
    assert_eq!(report["updated"], 1);
    assert_eq!(report["repos"][0]["files"][1]["status"], "refused");
    let text = fs::read_to_string(&file).unwrap();
    assert!(text.starts_with("before\r\n") && text.ends_with("\nafter"));
    assert!(text.contains("mima setup agent --print --actor bot"));
    assert!(text.len() < old.len());
    assert_eq!(db.refresh_agents().unwrap()["updated"], 0);
    assert_eq!(fs::read_to_string(&claude).unwrap(), broken);
}
