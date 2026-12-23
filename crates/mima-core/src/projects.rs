use crate::{Error, Mima, Result, store};
use regex::Regex;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::{
    env, fs,
    io::Write,
    path::{Path, PathBuf},
    sync::LazyLock,
};

struct Repo {
    root: String,
    remote: Option<String>,
}

fn normalize_remote(raw: &str) -> Option<String> {
    let url = raw.trim();
    let clean = if let Some((scheme, rest)) = url.split_once("://") {
        let rest = rest.split(['?', '#']).next()?;
        let (host, path) = rest.split_at(rest.find('/').unwrap_or(rest.len()));
        format!("{scheme}://{}{path}", host.rsplit('@').next()?)
    } else {
        url.to_owned()
    };
    let clean = clean.trim_end_matches('/');
    let clean = clean.strip_suffix(".git").unwrap_or(clean);
    (!clean.is_empty()).then(|| clean.to_owned())
}

// Read only local metadata. A linked worktree shares its main repo's config.
fn origin(git: &Path) -> Option<String> {
    static HEADER: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r#"^\[\s*remote\s+"origin"\s*\]$"#).unwrap());
    let common = fs::read_to_string(git.join("commondir"))
        .map(|s| git.join(s.trim()))
        .unwrap_or_else(|_| git.to_owned());
    let config = fs::read(common.join("config")).ok()?;
    let mut in_origin = false;
    for line in String::from_utf8_lossy(&config).lines().map(str::trim) {
        if line.starts_with('[') {
            in_origin = HEADER.is_match(line);
        } else if in_origin
            && let Some((key, value)) = line.split_once('=')
            && key.trim().eq_ignore_ascii_case("url")
        {
            let url = value.trim();
            return normalize_remote(
                url.strip_prefix('"')
                    .and_then(|s| s.strip_suffix('"'))
                    .unwrap_or(url),
            );
        }
    }
    None
}

impl Repo {
    fn detect(cwd: &Path) -> Result<Option<Self>> {
        let ceilings: Vec<_> =
            env::split_paths(&env::var_os("GIT_CEILING_DIRECTORIES").unwrap_or_default())
                .filter(|p| !p.as_os_str().is_empty())
                .filter_map(|p| p.canonicalize().ok())
                .collect();
        for top in cwd.canonicalize()?.ancestors() {
            if ceilings.iter().any(|c| c == top) {
                break;
            }
            let dot = top.join(".git");
            let git = if dot.is_dir() {
                dot
            } else if dot.is_file()
                && let Ok(text) = fs::read_to_string(&dot)
                && let Some(dir) = text.trim().strip_prefix("gitdir:")
            {
                top.join(dir.trim())
            } else {
                continue;
            };
            let root = top
                .to_str()
                .ok_or_else(|| Error::Invalid("project root must be UTF-8".into()))?
                .to_owned();
            return Ok(Some(Self {
                root,
                remote: origin(&git),
            }));
        }
        Ok(None)
    }
    fn suggested(&self) -> String {
        static INVALID: LazyLock<Regex> = LazyLock::new(|| Regex::new("[^a-z0-9_-]+").unwrap());
        let name = Path::new(&self.root)
            .file_name()
            .unwrap_or_default()
            .to_string_lossy()
            .to_lowercase();
        let slug = INVALID.replace_all(&name, "-");
        let slug = slug.trim_matches(['-', '_']);
        let slug = slug[..slug.len().min(64)].trim_end_matches(['-', '_']);
        if slug.is_empty() {
            "project".into()
        } else {
            slug.into()
        }
    }
    fn unlinked_key(&self) -> String {
        format!("unlinked:{}", self.root)
    }

    fn link(&self, db: &Connection, slug: &str) -> Result<()> {
        store::slug(slug)?;
        db.execute("DELETE FROM meta WHERE key=?", [self.unlinked_key()])?;
        db.execute("INSERT INTO repo_links(repo_root,remote_url,project_slug,created_at) VALUES(?,?,?,?)
            ON CONFLICT(repo_root) DO UPDATE SET remote_url=excluded.remote_url, project_slug=excluded.project_slug",
            params![self.root,self.remote,slug,store::now(db)?])?;
        Ok(())
    }

    fn linked(&self, db: &Connection) -> Result<Option<String>> {
        if let Some(slug) = db
            .query_row(
                "SELECT project_slug FROM repo_links WHERE repo_root=?",
                [&self.root],
                |row| row.get(0),
            )
            .optional()?
        {
            return Ok(Some(slug));
        }
        if self.remote.is_none()
            || db
                .prepare("SELECT 1 FROM meta WHERE key=?")?
                .exists([self.unlinked_key()])?
        {
            return Ok(None);
        }
        // Older libraries stored raw remotes. Never guess between projects.
        let mut stmt = db.prepare(
            "SELECT remote_url,project_slug FROM repo_links WHERE remote_url IS NOT NULL",
        )?;
        let mut rows = stmt.query([])?;
        let mut found = None;
        while let Some(row) = rows.next()? {
            if normalize_remote(&row.get::<_, String>(0)?) == self.remote {
                let slug: String = row.get(1)?;
                if found.as_ref().is_some_and(|s| s != &slug) {
                    return Ok(None);
                }
                found = Some(slug);
            }
        }
        Ok(found)
    }

    fn resolve(&self, db: &Connection) -> Result<Option<String>> {
        let tx = db.unchecked_transaction()?;
        let slug = self.linked(&tx)?;
        if let Some(name) = &slug
            && !db.is_readonly("main")?
            && !tx
                .prepare("SELECT 1 FROM repo_links WHERE repo_root=?")?
                .exists([&self.root])?
        {
            self.link(&tx, name)?;
        }
        tx.commit()?;
        Ok(slug)
    }
}

impl Mima {
    pub fn project_at(&self, cwd: &Path) -> Result<Option<String>> {
        let Some(repo) = Repo::detect(cwd)? else {
            return Ok(None);
        };
        repo.resolve(&self.db)?
            .map(Some)
            .ok_or_else(|| Error::RepoNotLinked {
                suggested: repo.suggested(),
                root: repo.root,
            })
    }
    pub fn setup_project(
        &mut self,
        cwd: &Path,
        action: Option<&str>,
        name: Option<&str>,
    ) -> Result<Value> {
        let Some(repo) = Repo::detect(cwd)? else {
            if action.is_some() {
                return Err(Error::Invalid(
                    "not inside a git repo; outside a repo Mima uses the general scope".into(),
                ));
            }
            return Ok(
                json!({"repo_root":null,"remote_url":null,"project_slug":null,"scope":"general"}),
            );
        };
        match action {
            None => {
                let slug = repo.resolve(&self.db)?;
                Ok(
                    json!({"repo_root":repo.root,"remote_url":repo.remote,"project_slug":slug,
                    "scope":slug.as_ref().map(|s|format!("project:{s}")),
                    "suggested_project":slug.is_none().then(||repo.suggested())}),
                )
            }
            Some("link") => {
                let slug = name
                    .filter(|s| !s.is_empty())
                    .map(str::to_owned)
                    .unwrap_or_else(|| repo.suggested());
                let tx = self.db.transaction()?;
                let existing=tx.prepare("SELECT 1 FROM requests WHERE project_slug=?1 UNION ALL SELECT 1 FROM reports WHERE project_slug=?1
                    UNION ALL SELECT 1 FROM decisions WHERE project_slug=?1 UNION ALL SELECT 1 FROM repo_links WHERE project_slug=?1")?.exists([&slug])?;
                let previous = repo.linked(&tx)?;
                repo.link(&tx, &slug)?;
                tx.commit()?;
                Ok(
                    json!({"repo_root":repo.root,"remote_url":repo.remote,"project_slug":slug,"existing_project":existing,"previous_project":previous}),
                )
            }
            Some("unlink") => {
                let tx = self.db.transaction()?;
                let removed =
                    tx.execute("DELETE FROM repo_links WHERE repo_root=?", [&repo.root])?;
                if removed == 0 {
                    return Err(Error::Missing(format!(
                        "this repo ({}) is not linked to a project",
                        repo.root
                    )));
                }
                if repo.remote.is_some() {
                    tx.execute(
                        "INSERT OR REPLACE INTO meta(key,value) VALUES (?, '1')",
                        [repo.unlinked_key()],
                    )?;
                }
                tx.commit()?;
                Ok(json!({"repo_root":repo.root,"removed_links":removed}))
            }
            Some(_) => Err(Error::Invalid("expected link or unlink".into())),
        }
    }
}

const START: &str =
    "<!-- mima:start (managed by `mima setup agent`; edits inside this block are replaced) -->";
const END: &str = "<!-- mima:end -->";
const REFUSAL: &str = "refusing to edit: the file has unmatched or repeated mima markers; fix them by hand (one `<!-- mima:start ... -->` line followed by one `<!-- mima:end -->` line)";

fn markers() -> Vec<(String, String)> {
    let mut markers = vec![("<!-- mima:start".into(), END.into())];
    if let Some(home) = env::var_os("HOME")
        && let Ok(old) = fs::read_to_string(Path::new(&home).join(".config/mima/previous-name"))
    {
        let old = old.trim();
        if old != "mima"
            && (1..=64).contains(&old.len())
            && old.bytes().all(|b| b.is_ascii_lowercase())
        {
            markers.push((format!("<!-- {old}:start"), format!("<!-- {old}:end -->")));
        }
    }
    markers
}

// Return byte offsets so all surrounding content, including CRLFs, survives unchanged.
fn managed_range(
    text: &str,
    markers: &[(String, String)],
    refresh: bool,
) -> Result<Option<std::ops::Range<usize>>> {
    let mut starts = Vec::new();
    let mut ends = Vec::new();
    let mut offset = 0;
    for line in text.split_inclusive('\n') {
        for (start, end) in markers {
            if line.trim().starts_with(start) {
                starts.push((offset, end));
            }
            if line.trim() == end {
                ends.push((offset + line.len(), end));
            }
        }
        offset += line.len();
    }
    match (starts.as_slice(), ends.as_slice()) {
        ([], _) if refresh || ends.is_empty() => Ok(None),
        ([(a, first)], [(b, last)]) if first == last && a < b => Ok(Some(*a..*b)),
        _ => Err(Error::Conflict(REFUSAL.into())),
    }
}

fn claude_hint(file: &Path, markers: &[(String, String)]) -> Option<&'static str> {
    if file.file_name()? != "AGENTS.md" {
        return None;
    }
    let claude = file.with_file_name("CLAUDE.md");
    if !claude.is_file() {
        return Some(
            "Claude Code reads CLAUDE.md, not AGENTS.md: if you use it, create CLAUDE.md with the line @AGENTS.md",
        );
    }
    let text = fs::read_to_string(claude).ok()?;
    if text
        .lines()
        .any(|line| matches!(line.trim(), "@AGENTS.md" | "@./AGENTS.md"))
        || markers.iter().any(|(start, _)| text.contains(start))
    {
        return None;
    }
    Some(
        "CLAUDE.md does not read AGENTS.md: add the line @AGENTS.md to it so Claude Code sees the routine",
    )
}

fn write_atomic(file: &Path, contents: &str) -> Result<()> {
    let tmp = file.with_file_name(format!(".mima-{}.tmp", uuid::Uuid::new_v4()));
    let mut options = fs::OpenOptions::new();
    options.create_new(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut out = options.open(&tmp)?;
    let result = (|| -> Result<()> {
        out.write_all(contents.as_bytes())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = if file.try_exists()? {
                file.metadata()?.permissions().mode() & 0o7777
            } else {
                0o644
            };
            out.set_permissions(fs::Permissions::from_mode(mode))?;
        }
        drop(out);
        fs::rename(&tmp, file)?;
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(tmp);
    }
    result
}

fn target_file(file: &Path) -> Result<PathBuf> {
    let file = std::path::absolute(file)?;
    if file.is_dir() {
        return Err(Error::Invalid(format!(
            "--file is a directory: {}",
            file.display()
        )));
    }
    if file.try_exists()? || file.is_symlink() {
        return Ok(file.canonicalize()?);
    }
    let parent = file
        .parent()
        .ok_or_else(|| Error::Invalid("expected a file path".into()))?;
    fs::create_dir_all(parent)?;
    Ok(parent.canonicalize()?.join(
        file.file_name()
            .ok_or_else(|| Error::Invalid("expected a file name".into()))?,
    ))
}

impl Mima {
    pub fn setup_agent(&self, file: &Path, print_only: bool, actor: &str) -> Result<Value> {
        let routine = if print_only {
            include_str!("routine.txt")
        } else {
            include_str!("compact.txt")
        }
        .replace("{agent}", actor);
        let block = format!("{START}\n{routine}{END}\n");
        if print_only {
            return Ok(
                json!({"status":"printed","file":null,"block":block,"warnings":[],"hint":null}),
            );
        }
        let file = target_file(file)?;
        let existing = match fs::read_to_string(&file) {
            Ok(text) => Some(text),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => None,
            Err(err) if err.kind() == std::io::ErrorKind::InvalidData => {
                return Err(Error::Invalid(format!(
                    "{} is not UTF-8 text; refusing to edit it",
                    file.display()
                )));
            }
            Err(err) => return Err(err.into()),
        };
        let markers = markers();
        let mut new = existing.clone().unwrap_or_default();
        if let Some(range) = managed_range(&new, &markers, false)? {
            new.replace_range(range, &block);
        } else {
            if !new.is_empty() && !new.ends_with("\n\n") {
                if !new.ends_with('\n') {
                    new.push('\n');
                }
                new.push('\n');
            }
            new.push_str(&block);
        }
        let status = if existing.as_ref() == Some(&new) {
            "unchanged"
        } else {
            write_atomic(&file, &new)?;
            if existing.is_some() {
                "updated"
            } else {
                "created"
            }
        };
        Ok(
            json!({"status":status,"file":file,"block":block,"warnings":[],"hint":claude_hint(&file,&markers)}),
        )
    }

    /// Updates managed blocks in linked checkouts. Skips symlinks and unmanaged files.
    pub fn refresh_agents(&self) -> Result<Value> {
        static ACTOR: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r"--actor ([A-Za-z0-9_.-]+)").unwrap());
        let markers = markers();
        let mut repos = Vec::new();
        let mut updated = 0;
        let mut stmt = self
            .db
            .prepare("SELECT repo_root,project_slug FROM repo_links ORDER BY repo_root")?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            let root = PathBuf::from(row.get::<_, String>(0)?);
            let mut repo =
                json!({"repo_root":root,"project_slug":row.get::<_,String>(1)?,"files":[]});
            let mut files = Vec::new();
            if !root.is_dir() {
                repo["missing"] = json!(true);
            } else {
                for name in ["AGENTS.md", "CLAUDE.md"] {
                    let file = root.join(name);
                    if file.is_symlink() || !file.is_file() {
                        continue;
                    }
                    let Ok(text) = fs::read_to_string(&file) else {
                        continue;
                    };
                    let range = match managed_range(&text, &markers, true) {
                        Ok(Some(range)) => range,
                        Ok(None) => continue,
                        Err(err) => {
                            files.push(
                                json!({"file":file,"status":"refused","reason":err.to_string()}),
                            );
                            continue;
                        }
                    };
                    let captures = ACTOR.captures(&text[range]);
                    let actor = captures.as_ref().map(|m| &m[1]).unwrap_or("claude");
                    let result = self.setup_agent(&file, false, actor)?;
                    if matches!(result["status"].as_str(), Some("created" | "updated")) {
                        updated += 1;
                    }
                    files.push(json!({"file":file,"status":result["status"],"agent":actor}));
                }
            }
            repo["files"] = json!(files);
            repos.push(repo);
        }
        Ok(json!({"repos":repos,"updated":updated}))
    }
}
