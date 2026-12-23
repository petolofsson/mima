use clap::{Args, Parser, Subcommand};
use mima_core::{Engine, Error, Mima, Result, evidence};
use serde_json::{Value, json};
use std::{
    env,
    io::{IsTerminal, Read},
    path::{Path, PathBuf},
};

#[derive(Parser)]
#[command(
    name = "mima",
    version,
    about = "Mima keeps research and decision history for coding agents on this machine."
)]
pub struct Cli {
    #[arg(long, global = true)]
    db: Option<PathBuf>,
    #[arg(long, global = true)]
    json: bool,
    #[arg(long, global = true)]
    project: Option<String>,
    #[arg(long,global=true,value_parser=["project","general","all"])]
    scope: Option<String>,
    #[arg(long, global = true)]
    actor: Option<String>,
    #[command(subcommand)]
    cmd: Command,
}
#[derive(Subcommand)]
enum Command {
    /// Create a new library without overwriting an existing file.
    Init,
    /// Validate the database and search indexes.
    Check,
    /// Serve the seven Mima tools over stdio.
    Mcp,
    Setup {
        #[command(subcommand)]
        cmd: Setup,
    },
    /// Update managed instructions in linked repositories.
    Refresh,
    Library {
        #[command(subcommand)]
        cmd: Library,
    },
    /// List recent unresolved work.
    Pending {
        #[arg(long, default_value = "4h")]
        since: String,
    },
    /// Show current scope, warnings and the next action.
    Next {
        #[arg(long)]
        compact: bool,
    },
    /// Search decisions and source evidence.
    Search {
        query: Option<String>,
        #[arg(long)]
        choices: bool,
        #[arg(long)]
        compact: bool,
        #[arg(long, default_value_t = 10)]
        limit: usize,
        #[arg(long = "type")]
        types: Vec<String>,
        #[arg(long = "tag")]
        tags: Vec<String>,
        #[arg(long, conflicts_with = "include_superseded")]
        active_only: bool,
        #[arg(long)]
        include_superseded: bool,
    },
    /// Read a record by ID.
    Read {
        id: String,
        #[arg(long, default_value_t = 0)]
        offset: usize,
        #[arg(long)]
        outline: bool,
        #[arg(long)]
        section: Option<String>,
        #[arg(long)]
        raw: bool,
    },
    /// Prepare a research prompt.
    Ask {
        text: Option<String>,
        #[arg(long, alias = "input", conflicts_with = "text")]
        prompt_file: Option<PathBuf>,
        #[arg(long)]
        question: Option<String>,
        #[arg(long, conflicts_with = "no_copy")]
        copy: bool,
        #[arg(long)]
        no_copy: bool,
    },
    /// Import an answer from a file, stdin (-), or the clipboard.
    Import {
        file: Option<PathBuf>,
        #[arg(long, conflicts_with = "latest")]
        request: Option<String>,
        #[arg(long)]
        latest: bool,
        #[arg(long)]
        provider: Option<String>,
        #[arg(long)]
        yes: bool,
    },
    #[command(hide = true)]
    Listen,
    /// Wait for a marked clipboard answer.
    Wait {
        request_id: Option<String>,
        #[arg(long,default_value_t=1800,value_parser=clap::value_parser!(u64).range(1..))]
        timeout: u64,
    },
    Decision {
        #[command(subcommand)]
        cmd: Decision,
    },
    #[command(hide = true)]
    Reindex(Reindex),
}
#[derive(Subcommand)]
enum Setup {
    Project {
        #[command(subcommand)]
        cmd: Option<Project>,
    },
    /// Add or update the short Mima instructions in an agent file.
    Agent {
        #[arg(long, default_value = "AGENTS.md")]
        file: PathBuf,
        /// Show the full research and verification routine without editing the file.
        #[arg(long)]
        print: bool,
    },
}
#[derive(Subcommand)]
enum Project {
    Link {
        slug: Option<String>,
        #[arg(long, default_value = ".")]
        repo: PathBuf,
    },
    Unlink,
}
#[derive(Args)]
struct Reindex {
    #[arg(long)]
    provider: Option<String>,
    #[arg(long)]
    all: bool,
}
#[derive(Subcommand)]
enum Library {
    Backup {
        file: PathBuf,
    },
    Restore {
        file: PathBuf,
        #[arg(long)]
        yes: bool,
    },
    Reindex(Reindex),
}
#[derive(Subcommand)]
enum Decision {
    Add {
        #[arg(long)]
        input: Option<PathBuf>,
        #[arg(long)]
        choice: Option<String>,
        #[arg(long)]
        rationale: Option<String>,
        #[arg(long)]
        rules_out: Option<String>,
        #[arg(long = "report")]
        reports: Vec<String>,
        #[arg(long)]
        supersedes: Option<String>,
    },
    Review {
        id: String,
        #[arg(long)]
        input: Option<PathBuf>,
        #[arg(long)]
        finding: Vec<String>,
        #[arg(long)]
        uncertainty: Vec<String>,
        #[arg(long)]
        citation: Vec<String>,
        #[arg(long)]
        provider: Option<String>,
        #[arg(long)]
        summary: Option<String>,
        #[arg(long = "tag")]
        tags: Vec<String>,
        #[arg(long)]
        draft: bool,
    },
    Implement {
        #[arg(long)]
        decision: String,
        #[arg(long)]
        repo: String,
        #[arg(long = "ref")]
        change: String,
        #[arg(long)]
        notes: Option<String>,
        #[arg(long)]
        verify_cmd: Option<String>,
    },
    Verify {
        #[arg(long)]
        implementation: String,
        #[arg(long,conflicts_with_all=["run","run_saved"])]
        status: Option<String>,
        #[arg(long, conflicts_with = "run_saved")]
        run: Option<String>,
        #[arg(long)]
        run_saved: bool,
        #[arg(long)]
        notes: Option<String>,
    },
    Trace {
        decision_id: Option<String>,
        #[arg(long,default_value="text",value_parser=["text","mermaid"])]
        format: String,
    },
}
fn invalid(s: &str) -> Error {
    Error::Invalid(s.into())
}
fn bytes(path: &Path) -> Result<Vec<u8>> {
    if path == Path::new("-") {
        let mut data = Vec::new();
        std::io::stdin().read_to_end(&mut data)?;
        Ok(data)
    } else {
        Ok(std::fs::read(path)?)
    }
}
fn fields(path: Option<PathBuf>, keys: &[&str]) -> Result<Value> {
    let Some(path) = path else {
        return Ok(json!({}));
    };
    let v: Value = serde_json::from_slice(&bytes(&path)?)?;
    if !v
        .as_object()
        .is_some_and(|o| o.keys().all(|k| keys.contains(&k.as_str())))
    {
        return Err(invalid("unexpected input fields"));
    }
    Ok(v)
}
fn merge(v: &mut Value, key: &str, items: Vec<String>) -> Result<()> {
    if items.is_empty() {
        return Ok(());
    }
    if v.get(key).is_none() {
        v[key] = json!([])
    }
    v[key]
        .as_array_mut()
        .ok_or_else(|| invalid("expected a list"))?
        .extend(items.into_iter().map(Value::String));
    Ok(())
}
#[cfg(unix)]
pub mod installed;
#[derive(serde::Deserialize)]
struct Install {
    db: PathBuf,
    device: u64,
    inode: u64,
}
struct LibraryPath {
    path: PathBuf,
    pin: Option<Install>,
}
impl LibraryPath {
    fn open(&self, write: bool) -> Result<Mima> {
        #[cfg(unix)]
        if let Some(i) = &self.pin {
            use std::os::unix::fs::MetadataExt;
            let m = self.path.symlink_metadata()?;
            if !self.path.is_absolute() || !m.is_file() || (m.dev(), m.ino()) != (i.device, i.inode)
            {
                return Err(Error::Conflict(
                    "installed database changed, check deployment".into(),
                ));
            }
            if write {
                return Mima::open_installed(&self.path, i.device, i.inode);
            }
        }
        if write {
            Mima::open_writer(&self.path)
        } else {
            Mima::open(&self.path)
        }
    }
}
impl Cli {
    pub fn run(mut self) -> Result<Option<Value>> {
        self.json = true;
        self.execute(None)
    }
    fn execute(self, installation: Option<Install>) -> Result<Option<Value>> {
        let installed = installation.is_some();
        let override_path = self.db.or_else(|| {
            if installed {
                env::var_os("MIMA_DB")
                    .filter(|p| !p.is_empty())
                    .map(PathBuf::from)
            } else {
                None
            }
        });
        let override_path = override_path.or_else(|| {
            let install = installation.as_ref()?;
            let base = env::var_os("XDG_DATA_HOME").filter(|p| !p.is_empty())?;
            Some(
                PathBuf::from(base)
                    .join(install.db.parent()?.file_name()?)
                    .join(install.db.file_name()?),
            )
        });
        let path = override_path
            .or_else(|| installation.as_ref().map(|i| i.db.clone()))
            .ok_or_else(|| invalid("provide --db with a scratch path"))?;
        let pin = installation.filter(|i| path == i.db);
        let library = LibraryPath { path, pin };
        let path = &library.path;
        let explicit = self
            .actor
            .or_else(|| env::var("MIMA_ACTOR").ok())
            .filter(|s| !s.trim().is_empty());
        let actor = explicit
            .as_deref()
            .unwrap_or(if matches!(self.cmd, Command::Mcp) {
                "mcp"
            } else if installed {
                "owner"
            } else {
                "cli"
            });
        let ok = Some(json!({"ok":true}));
        match &self.cmd {
            Command::Init => {
                if library.pin.is_some() {
                    return Err(invalid("init requires a new scratch path"));
                }
                Mima::create(path)?.check()?;
                return Ok(ok);
            }
            Command::Check => {
                library.open(false)?.check()?;
                return Ok(ok);
            }
            Command::Mcp => {
                mima_mcp::serve_with(actor, |w| library.open(w))?;
                return Ok(None);
            }
            Command::Library {
                cmd: Library::Restore { file, yes },
            } => {
                if !yes {
                    return Err(Error::Conflict("restore requires --yes".into()));
                }
                #[cfg(unix)]
                if library.pin.is_some() {
                    let mut v = library.open(true)?.restore_installed(file)?;
                    v["ok"] = json!(true);
                    return Ok(Some(v));
                }
                Mima::open(file)?.restore_scratch(path)?;
                return Ok(ok);
            }
            _ => {}
        }
        let read = matches!(
            self.cmd,
            Command::Next { .. }
                | Command::Search { .. }
                | Command::Read { .. }
                | Command::Pending { .. }
                | Command::Decision {
                    cmd: Decision::Trace { .. }
                }
                | Command::Library {
                    cmd: Library::Backup { .. }
                }
                | Command::Setup {
                    cmd: Setup::Agent { .. } | Setup::Project { cmd: None }
                }
                | Command::Refresh
        );
        let mut db = library.open(!read)?;
        let mut engine = Engine::default();
        let cwd = env::current_dir()?;
        let scope = self.scope.as_deref();
        let general = scope == Some("general");
        let project = self.project.as_deref();
        if (general && project.is_some())
            || (scope == Some("all")
                && (!matches!(self.cmd, Command::Search { .. }) || project.is_some()))
        {
            return Err(invalid("conflicting scope"));
        }
        let resolve = |db: &Mima| -> Result<Option<String>> {
            if general {
                Ok(None)
            } else if project.is_some() {
                Ok(self.project.clone())
            } else {
                db.project_at(&cwd)
            }
        };
        let check = |db: &Mima, id: &str| -> Result<Option<String>> {
            let owner = db.record_project(id)?;
            if (general || project.is_some()) && owner.as_deref() != project {
                return Err(Error::Conflict("project mismatch".into()));
            }
            Ok(owner)
        };
        let send =
            |db: &mut Mima, engine: &mut Engine, name: &str, mut a: Value| -> Result<Value> {
                if a.get("project").is_none() {
                    a["project"] = json!(project)
                }
                a["scope"] = json!(scope);
                mima_mcp::dispatch(engine, db, name, &a, actor)
            };
        let mut result = match self.cmd {
            Command::Setup { cmd } => match cmd {
                Setup::Project { cmd } => match cmd {
                    Some(Project::Link { slug, repo }) => {
                        db.setup_project(&repo, Some("link"), slug.as_deref())?
                    }
                    Some(Project::Unlink) => db.setup_project(&cwd, Some("unlink"), None)?,
                    None => db.setup_project(&cwd, None, None)?,
                },
                Setup::Agent { file, print } => {
                    db.setup_agent(&file, print, explicit.as_deref().unwrap_or("claude"))?
                }
            },
            Command::Refresh => db.refresh_agents()?,
            Command::Library {
                cmd: Library::Backup { file },
            } => db.backup_info(&file)?,
            Command::Library {
                cmd: Library::Reindex(r),
            }
            | Command::Reindex(r) => engine.maintain(&mut db, r.provider.as_deref(), r.all)?,
            Command::Pending { since } => {
                db.pending_scope(resolve(&db)?.as_deref(), general, &since)?
            }
            Command::Next { compact } => send(
                &mut db,
                &mut engine,
                "mima_next",
                json!({"compact":compact}),
            )?,
            Command::Search {
                query,
                choices,
                compact,
                types,
                tags,
                limit,
                active_only,
                ..
            } => {
                let mut res = send(
                    &mut db,
                    &mut engine,
                    "mima_search",
                    json!({"query":query.as_deref().unwrap_or(""),"choices":choices,"compact":compact,"types":types,"tags":tags,"limit":limit,"include_superseded":!active_only}),
                )?;
                if query.is_none() {
                    res["query"] = Value::Null
                }
                res
            }
            Command::Read {
                id,
                offset,
                outline,
                section,
                raw,
            } => {
                let p = check(&db, &id)?;
                if raw {
                    if offset != 0 || outline || section.is_some() {
                        return Err(invalid("raw reads must include the whole report"));
                    }
                    db.raw_report(&id)?
                } else {
                    db.read(p.as_deref(), &id, offset, outline, section.as_deref())?
                }
            }
            Command::Ask {
                text,
                prompt_file,
                question,
                copy,
                no_copy,
            } => {
                let prompt = match (text, prompt_file) {
                    (Some(t), _) => t,
                    (None, None) if std::io::stdin().is_terminal() => {
                        return Err(invalid("provide a question or --prompt-file"));
                    }
                    (_, p) => String::from_utf8(bytes(p.as_deref().unwrap_or(Path::new("-")))?)
                        .map_err(|_| invalid("expected UTF-8 prompt"))?,
                };
                let copy = copy
                    || (!no_copy
                        && !self.json
                        && std::io::stdout().is_terminal()
                        && std::io::stderr().is_terminal());
                db.ask_with(
                    resolve(&db)?.as_deref(),
                    &prompt,
                    question.as_deref(),
                    copy,
                    actor,
                )?
            }
            Command::Import {
                file,
                request,
                provider,
                yes,
                latest,
            } => {
                let body = file.as_deref().map(bytes).transpose()?;
                let source = match file.as_deref().and_then(Path::to_str) {
                    None => "<clipboard>",
                    Some("-") => "<stdin>",
                    Some(s) => s,
                };
                let mut r = db.capture_bytes(
                    if general { Some("") } else { project },
                    request.as_deref(),
                    body.as_deref(),
                    source,
                    provider.as_deref(),
                    latest,
                    yes,
                    actor,
                )?;
                r["duplicate"] = json!(r["status"] == "duplicate");
                mima_mcp::refresh_saved(&mut engine, &mut db, &mut r);
                evidence(r)
            }
            Command::Listen => db.listen(actor)?,
            Command::Wait {
                request_id,
                timeout,
            } => db.wait(request_id.as_deref(), timeout, actor)?,
            Command::Decision { cmd } => match cmd {
                Decision::Add {
                    input,
                    choice,
                    rationale,
                    rules_out,
                    reports,
                    supersedes,
                } => {
                    let mut v = fields(
                        input,
                        &[
                            "choice",
                            "rationale",
                            "rules_out",
                            "reports",
                            "supersedes",
                            "project",
                        ],
                    )?;
                    if let Some(p) = v.get("project").filter(|x| !x.is_null())
                        && (!p.is_string() || project.is_some_and(|s| p != s))
                    {
                        return Err(invalid("conflicting project"));
                    }
                    for (k, val) in [
                        ("choice", choice),
                        ("rationale", rationale),
                        ("rules_out", rules_out),
                        ("supersedes", supersedes),
                    ] {
                        if let Some(val) = val {
                            if !v[k].is_null() {
                                return Err(invalid("duplicate field"));
                            }
                            v[k] = json!(val)
                        }
                    }
                    merge(&mut v, "reports", reports)?;
                    v["action"] = json!("add");
                    send(&mut db, &mut engine, "mima_decision", v)?
                }
                Decision::Review {
                    id,
                    input,
                    finding,
                    uncertainty,
                    citation,
                    provider,
                    summary,
                    tags,
                    draft,
                } => {
                    check(&db, &id)?;
                    let mut v = fields(
                        input,
                        &[
                            "findings",
                            "uncertainties",
                            "citations",
                            "tags",
                            "summary",
                            "provider",
                        ],
                    )?;
                    for (k, items) in [
                        ("findings", finding),
                        ("uncertainties", uncertainty),
                        ("citations", citation),
                        ("tags", tags),
                    ] {
                        merge(&mut v, k, items)?
                    }
                    if let Some(p) = provider {
                        v["provider"] = json!(p)
                    }
                    if let Some(s) = summary {
                        v["summary"] = json!(s)
                    }
                    let mut r = db.review_with(&id, &v, actor, draft)?;
                    mima_mcp::refresh_saved(&mut engine, &mut db, &mut r);
                    evidence(r)
                }
                Decision::Implement {
                    decision,
                    repo,
                    change,
                    notes,
                    verify_cmd,
                } => {
                    check(&db, &decision)?;
                    db.implement_with_command(
                        &decision,
                        &repo,
                        &change,
                        notes.as_deref(),
                        actor,
                        verify_cmd.as_deref(),
                    )?
                }
                Decision::Verify {
                    implementation,
                    status,
                    run,
                    run_saved,
                    notes,
                } => {
                    check(&db, &implementation)?;
                    if let Some(s) = status {
                        db.verify(&implementation, &s, notes.as_deref(), actor)?
                    } else if run_saved || run.is_some() {
                        evidence(db.run_check(
                            &implementation,
                            run.as_deref(),
                            notes.as_deref(),
                            actor,
                        )?)
                    } else {
                        return Err(invalid("provide --status, --run or --run-saved"));
                    }
                }
                Decision::Trace {
                    decision_id,
                    format,
                } => {
                    if decision_id.is_some() && project.is_some() {
                        return Err(invalid("pass either a decision ID or a project"));
                    }
                    let p = if decision_id.is_none() {
                        resolve(&db)?
                    } else {
                        None
                    };
                    db.trace(
                        decision_id.as_deref(),
                        p.as_deref(),
                        if self.json && format == "text" {
                            "json"
                        } else {
                            &format
                        },
                    )?
                }
            },
            _ => unreachable!(),
        };
        if !matches!(result["status"].as_str(), Some("printed"))
            && result.get("paste_ready_prompt").is_none()
        {
            mima_core::sanitize(&mut result);
        }
        result["ok"] = json!(true);
        Ok(Some(result))
    }
}
