use super::*;
use std::{
    env,
    fs::{File, OpenOptions},
    io::{Read, Write},
    os::unix::{
        fs::{OpenOptionsExt, PermissionsExt},
        process::CommandExt,
    },
    path::PathBuf,
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};
pub(super) const MAX: usize = 20 * 1024 * 1024;

static PREFIX: LazyLock<String> = LazyLock::new(|| {
    if let Some(home) = env::var_os("HOME")
        && let Ok(old) =
            std::fs::read_to_string(Path::new(&home).join(".config/mima/previous-name"))
    {
        let old = old.trim();
        if (1..=64).contains(&old.len()) && old.bytes().all(|c| c.is_ascii_lowercase()) {
            return format!("(?:mima|{old})");
        }
    }
    "mima".into()
});
const ID: &str = r"req_(?:[0-9a-f-]{36}|[2-9a-hjkmnp-z]{8})";
static LINE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&r"(?i)^\s*(?:>\s*)*(?:(?:[-*+]|\d{1,3}[.)])\s+)?(?:#{1,6}\s+)?[*_`]{0,3}PREFIX[- ]?request(?:[- ]?(start|end))?[*_`]{0,3}\s*:\s*[*_`]{0,3}\s*[*_`]{0,3}(ID)\s*[*_`]{0,3}\.?[*_`]{0,3}\s*$".replace("PREFIX",&PREFIX).replace("ID",ID)).unwrap()
});
static META: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        &r"(?i)^[\s>*_`#+-]*PREFIX-(summary|tags)[*_`\s]*:[*_`\s]*(.*?)[\s*_`]*$"
            .replace("PREFIX", &PREFIX),
    )
    .unwrap()
});
fn clean(line: &str) -> std::borrow::Cow<'_, str> {
    if line.is_ascii() && !line.contains('\\') {
        return line.into();
    }
    line.replace(
        ['\u{200b}', '\u{200c}', '\u{200d}', '\u{2060}', '\u{feff}'],
        "",
    )
    .replace(
        ['\u{a0}', '\u{202f}', '\u{2007}', '\u{2009}', '\u{200a}'],
        " ",
    )
    .replace(['‐', '‑', '‒', '–', '—', '―', '−'], "-")
    .replace("\\-", "-")
    .replace("req\\_", "req_")
    .into()
}
pub(super) fn meta(line: &str) -> Option<(bool, String)> {
    let s = clean(line);
    META.captures(&s)
        .map(|m| (m[1].eq_ignore_ascii_case("summary"), m[2].trim().into()))
}
fn front(lines: &[&str]) -> usize {
    if lines.first().is_some_and(|s| s.trim_end() == "---") {
        return lines
            .iter()
            .skip(1)
            .position(|s| matches!(s.trim_end(), "---" | "..."))
            .map_or(0, |i| i + 2);
    }
    0
}
pub(super) fn plain(text: &str) -> Vec<&str> {
    let lines: Vec<_> = text.trim_start_matches('\u{feff}').lines().collect();
    let start = front(&lines);
    lines
        .into_iter()
        .skip(start)
        .filter(|l| {
            let s = clean(l);
            !LINE.is_match(&s)
                && !META.is_match(&s)
                && !s.trim().starts_with("End your reply with these ")
                && !s.trim().starts_with("Be concise: lead with the answer")
        })
        .collect()
}
pub(super) fn preview(text: &str) -> String {
    plain(text)
        .into_iter()
        .map(str::trim)
        .find(|s| {
            !s.is_empty()
                && ![
                    "Start your reply by copying the next line",
                    "Begin your reply with this exact line",
                    "(Start your answer with the line above",
                ]
                .iter()
                .any(|p| s.starts_with(p))
        })
        .map_or_else(String::new, |s| truncate(s, 100))
}
pub(super) struct Marker {
    pub id: Option<String>,
    pub cut: bool,
}
pub(super) fn markers(body: &str) -> Result<Marker> {
    static FM: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            &r#"^PREFIX_request\s*:\s+["']?(req_[\w-]+)["']?\s*(?:#.*)?$"#
                .replace("PREFIX", &PREFIX),
        )
        .unwrap()
    });
    static VALID: LazyLock<Regex> = LazyLock::new(|| Regex::new(&format!("(?i)^{ID}$")).unwrap());
    let lines: Vec<_> = body.trim_start_matches('\u{feff}').lines().collect();
    let end = front(&lines);
    let mut fence = None;
    let mut inner = vec![];
    let mut quoted = vec![];
    let mut ids = vec![];
    let mut has_content = false;
    let mut malformed = false;
    for (i, line) in lines.iter().enumerate() {
        let s = line.trim_start_matches(' ');
        if i < end {
            if let Some(m) = FM.captures(line) {
                if VALID.is_match(&m[1]) {
                    ids.push((m[1].to_lowercase(), "start".to_string()))
                } else {
                    malformed = true
                }
            }
        } else {
            if line.len() - s.len() <= 3
                && let Some(c @ ('~' | '`')) = s.chars().next()
            {
                let len = s.chars().take_while(|x| *x == c).count();
                if let Some((ch, n)) = fence {
                    if ch == c && len >= n && len == s.trim_end().len() {
                        if inner.len() == 1 {
                            quoted.push(inner[0])
                        }
                        inner.clear();
                        fence = None;
                        continue;
                    }
                } else if len >= 3 && (c == '~' || !s[len..].contains('`')) {
                    fence = Some((c, len));
                    continue;
                }
            }
            if fence.is_some() {
                if !s.trim().is_empty() {
                    inner.push(*line);
                    if !LINE.is_match(&clean(line)) {
                        has_content = true
                    }
                }
                continue;
            }
        }
        let s = clean(line);
        if let Some(m) = LINE.captures(&s) {
            ids.push((
                m[2].to_lowercase(),
                m.get(1)
                    .map_or(String::new(), |s| s.as_str().to_lowercase()),
            ))
        } else if i >= end && !s.trim().is_empty() && !META.is_match(&s) {
            has_content = true
        }
    }
    if ids.is_empty() {
        for line in quoted {
            if let Some(m) = LINE.captures(&clean(line)) {
                ids.push((
                    m[2].to_lowercase(),
                    m.get(1)
                        .map_or(String::new(), |s| s.as_str().to_lowercase()),
                ))
            }
        }
    }
    if !ids.is_empty() && (malformed || ids.iter().any(|r| r.0 != ids[0].0)) {
        return Err(Error::Conflict("conflicting request markers".into()));
    }
    if !ids.is_empty() && !has_content {
        return Err(Error::Invalid("answer contains only metadata".into()));
    }
    let cut = ids.iter().any(|r| r.1 == "start")
        && !ids.iter().any(|r| r.1 == "end")
        && metadata(body).0.is_none();
    Ok(Marker {
        id: ids.into_iter().next().map(|r| r.0),
        cut,
    })
}
fn words(s: &str) -> Vec<String> {
    plain(s)
        .join("\n")
        .to_lowercase()
        .split(|c: char| !c.is_alphanumeric())
        .filter(|w| !w.is_empty())
        .map(String::from)
        .collect()
}
pub(super) fn echo(text: &str, prompt: &str, known: &str) -> bool {
    if text.trim() == prompt.trim() || text.trim() == known.trim() {
        return true;
    }
    let p = words(prompt);
    let a = words(text);
    if p.is_empty() || a.is_empty() {
        return false;
    }
    let n = p.len().min(2);
    let target: HashSet<_> = p.windows(n).collect();
    let seen: HashSet<_> = a.windows(n).collect();
    if target.intersection(&seen).count() * 5 < target.len() * 4 {
        return false;
    }
    let known: HashSet<_> = words(known).into_iter().chain(p).collect();
    a.into_iter()
        .filter(|w| !known.contains(w))
        .collect::<HashSet<_>>()
        .len()
        <= 10
}

const PASTE: &[(&str, &[&str])] = &[
    ("wl-paste", &["--type", "text", "--no-newline"]),
    ("xclip", &["-selection", "clipboard", "-o"]),
    ("xsel", &["--clipboard", "--output"]),
    ("pbpaste", &[]),
];
const COPY: &[(&str, &[&str])] = &[
    ("wl-copy", &[]),
    ("xclip", &["-selection", "clipboard"]),
    ("xsel", &["--clipboard", "--input"]),
    ("pbcopy", &[]),
];
fn env_value(key: &str) -> String {
    env::var(key).unwrap_or_default()
}
fn gnome() -> bool {
    (env_value("XDG_SESSION_TYPE") == "wayland" || !env_value("WAYLAND_DISPLAY").is_empty())
        && env_value("XDG_CURRENT_DESKTOP")
            .split(':')
            .any(|s| s.eq_ignore_ascii_case("gnome"))
}
fn reachable() -> bool {
    let wayland = env_value("WAYLAND_DISPLAY");
    if cfg!(target_os = "macos")
        || !gnome()
            && !wayland.is_empty()
            && Path::new(&env_value("XDG_RUNTIME_DIR"))
                .join(wayland)
                .exists()
    {
        return true;
    }
    let display = env_value("DISPLAY");
    let (host, num) = display.rsplit_once(':').unwrap_or(("", &display));
    !display.is_empty()
        && (!matches!(host, "" | "unix")
            || Path::new(&format!(
                "/tmp/.X11-unix/X{}",
                num.split('.').next().unwrap_or_default()
            ))
            .exists())
}
fn available() -> bool {
    PASTE.iter().any(|(tool, _)| {
        (!gnome() || *tool != "wl-paste")
            && env::split_paths(&env::var_os("PATH").unwrap_or_default()).any(|p| {
                p.join(tool)
                    .metadata()
                    .is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
            })
    })
}
// Drain the pipe while waiting, including when a helper blocks on a large copy.
fn run(tool: &str, args: &[&str], input: Option<&str>) -> Option<Vec<u8>> {
    let mut child = Command::new(tool)
        .args(args)
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(if input.is_none() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let start = Instant::now();
    let mut data = vec![];
    let io = if let Some(text) = input {
        let mut pipe = child.stdin.take()?;
        let bytes = text.as_bytes().to_vec();
        thread::spawn(move || pipe.write_all(&bytes).map(|_| vec![]))
    } else {
        let pipe = child.stdout.take()?;
        thread::spawn(move || {
            pipe.take((MAX + 1) as u64)
                .read_to_end(&mut data)
                .map(|_| data)
        })
    };
    loop {
        if start.elapsed() >= Duration::from_secs(5) {
            let _ = child.kill();
            let _ = child.wait();
            return None;
        }
        if let Some(status) = child.try_wait().ok()? {
            if !status.success() {
                return None;
            }
            if io.is_finished() {
                return io.join().ok()?.ok();
            }
        }
        thread::sleep(Duration::from_millis(10))
    }
}
pub(super) fn copy(text: &str) -> Option<&'static str> {
    COPY.iter()
        .find_map(|(name, args)| run(name, args, Some(text)).map(|_| *name))
}
pub(super) fn paste(polling: bool) -> Option<Vec<u8>> {
    let mut empty = None;
    for (name, args) in PASTE {
        if polling && gnome() && *name == "wl-paste" {
            continue;
        }
        if let Some(data) = run(name, args, None) {
            if !data.is_empty() {
                return Some(data);
            }
            empty = Some(data)
        }
    }
    empty
}
impl Mima {
    fn lock_path(&self) -> PathBuf {
        PathBuf::from(format!(
            "{}.listen.lock",
            self.db.path().unwrap_or_default()
        ))
    }
    fn running(&self) -> bool {
        File::open(self.lock_path())
            .is_ok_and(|f| matches!(f.try_lock_shared(), Err(std::fs::TryLockError::WouldBlock)))
    }
    pub(super) fn start_listener(&self, actor: &str) -> bool {
        if !env_value("MIMA_NO_LISTEN").is_empty() || !reachable() || !available() {
            return false;
        }
        if self.running() {
            return true;
        }
        let (Ok(exe), Some(db)) = (env::current_exe(), self.db.path()) else {
            return false;
        };
        let mut cmd = Command::new(exe);
        cmd.args(["--db", db, "listen"])
            .env("MIMA_ACTOR", actor)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .current_dir("/");
        // SAFETY: setsid is async-signal-safe and does not access Rust-managed state.
        unsafe {
            cmd.pre_exec(|| {
                if libc::setsid() == -1 {
                    Err(std::io::Error::last_os_error())
                } else {
                    Ok(())
                }
            });
        }
        match cmd.spawn() {
            Ok(mut child) => {
                thread::spawn(move || {
                    let _ = child.wait();
                });
                true
            }
            Err(_) => false,
        }
    }
    pub(super) fn waiting(&self, p: Option<&str>) -> Result<Vec<String>> {
        Ok(self.db.prepare("SELECT id FROM requests WHERE ingestion_state='awaiting_report' AND project_slug IS ? ORDER BY created_at DESC,rowid DESC")?.query_map([p],|r|r.get(0))?.collect::<rusqlite::Result<_>>()?)
    }
    fn poll_answer(
        &mut self,
        wanted: &[String],
        last: &mut Option<[u8; 32]>,
        actor: &str,
        check: bool,
        engine: &mut Engine,
    ) -> Result<Option<Value>> {
        let Some(data) = paste(true) else {
            if check && (!available() || !reachable()) {
                return Err(Error::Invalid(if gnome(){"on GNOME Wayland mima wait needs xclip or xsel, or copy the answer and run mima import"}else{"no clipboard tool could reach your desktop session, copy the answer and run mima import"}.into()));
            }
            return Ok(None);
        };
        if data.is_empty() || data.len() > MAX {
            return Ok(None);
        }
        let sha: [u8; 32] = Sha256::digest(&data).into();
        if *last == Some(sha) {
            return Ok(None);
        }
        let Ok(marker) = markers(&String::from_utf8_lossy(&data)) else {
            *last = Some(sha);
            return Ok(None);
        };
        let Some(req) = marker.id.clone().filter(|id| wanted.contains(id)) else {
            *last = Some(sha);
            return Ok(None);
        };
        let cut = marker.cut;
        let result = self.ingest(
            None,
            Some(&req),
            &data,
            "<clipboard>",
            None,
            true,
            actor,
            "marker",
            marker,
            false,
        );
        let mut out = match result {
            Ok(v) => v,
            Err(Error::Invalid(_) | Error::Conflict(_) | Error::Missing(_)) => {
                *last = Some(sha);
                return Ok(None);
            }
            Err(e) => return Err(e),
        };
        *last = Some(sha);
        if out["status"] == "imported"
            && let Some(key) = out["report_id"].as_str()
        {
            let _ = engine.refresh_report(self, key);
        }
        for k in ["target", "trust", "evidence_notice"] {
            remove(&mut out, k)
        }
        out["looks_cut_off"] = json!(cut);
        Ok(Some(out))
    }
    pub fn listen(&mut self, actor: &str) -> Result<Value> {
        let lock = OpenOptions::new()
            .create(true)
            .append(true)
            .read(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(self.lock_path())?;
        match lock.try_lock() {
            Err(std::fs::TryLockError::WouldBlock) => {
                return Ok(json!({"status":"already_running","imported":[]}));
            }
            Err(std::fs::TryLockError::Error(e)) => return Err(e.into()),
            Ok(()) => (),
        }
        lock.set_len(0)?;
        let mut last = None;
        let mut imported = vec![];
        let mut engine = Engine::default();
        while lock.metadata()?.len() == 0 {
            let tick = (|| -> Result<bool> {
                let wanted=self.db.prepare("SELECT id FROM requests WHERE ingestion_state='awaiting_report' AND created_at>=strftime('%Y-%m-%dT%H:%M:%f000Z','now','-2 hours') ORDER BY created_at DESC,rowid DESC")?.query_map([],|r|r.get::<_,String>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
                if wanted.is_empty() {
                    return Ok(false);
                }
                if let Some(v) = self.poll_answer(&wanted, &mut last, actor, false, &mut engine)? {
                    imported.push(v["report_id"].clone())
                }
                Ok(true)
            })();
            match tick {
                Ok(false) => break,
                Err(Error::Sql(rusqlite::Error::SqliteFailure(e, _)))
                    if matches!(
                        e.code,
                        rusqlite::ErrorCode::DatabaseBusy | rusqlite::ErrorCode::DatabaseLocked
                    ) => {}
                Err(e) => return Err(e),
                Ok(true) => (),
            }
            thread::sleep(Duration::from_secs(1))
        }
        Ok(json!({"status":"idle","imported":imported}))
    }
    pub fn wait(&mut self, id: Option<&str>, timeout: u64, actor: &str) -> Result<Value> {
        self.wait_at(&env::current_dir()?, id, timeout, actor)
    }
    pub fn wait_at(
        &mut self,
        cwd: &Path,
        id: Option<&str>,
        timeout: u64,
        actor: &str,
    ) -> Result<Value> {
        if timeout == 0 {
            return Err(Error::Invalid("timeout must be positive".into()));
        }
        let wanted = if let Some(req) = id {
            let req = req.trim().to_ascii_lowercase();
            if !self
                .db
                .prepare("SELECT 1 FROM requests WHERE id=?")?
                .exists([&req])?
            {
                return Err(Error::Missing(req));
            }
            vec![req]
        } else {
            self.waiting(self.project_at(cwd)?.as_deref())?
        };
        if wanted.is_empty() {
            return Err(Error::Missing(
                "no request is waiting for an answer here: run mima ask first".into(),
            ));
        }
        if cfg!(target_os = "macos") && !self.running() {
            eprintln!(
                "If macOS asks whether your terminal may paste from other apps, choose Allow or copy the answer and run mima import."
            )
        }
        let start = Instant::now();
        let mut last = None;
        let mut engine = Engine::default();
        let ids = serde_json::to_string(&wanted)?;
        let mut out = loop {
            let answer=self.db.query_row(
                "SELECT id,request_id,raw_bytes FROM reports WHERE request_id IN (SELECT value FROM json_each(?))
                 ORDER BY imported_at DESC,rowid DESC LIMIT 1",
                [&ids], |r|Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?,r.get::<_,Vec<u8>>(2)?))
            ).optional()?;
            if let Some((key, req, raw)) = answer {
                let cut = markers(&String::from_utf8_lossy(&raw)).is_ok_and(|m| m.cut);
                break json!({"status":"already_imported","report_id":key,"request_id":req,"looks_cut_off":cut});
            }
            if !self.running()
                && let Some(out) = self.poll_answer(&wanted, &mut last, actor, true, &mut engine)?
            {
                break out;
            }
            if start.elapsed().as_secs() >= timeout {
                return Err(Error::Missing(format!(
                    "timeout: no answer was copied within {timeout} seconds, copy the reply and run mima import"
                )));
            }
            thread::sleep(Duration::from_secs(1))
        };
        let question: String = self.db.query_row(
            "SELECT question FROM requests WHERE id=?",
            [out["request_id"].as_str()],
            |r| r.get(0),
        )?;
        out["question"] = json!(question);
        out["waited_seconds"] = json!(start.elapsed().as_secs_f64().round() as u64);
        out["next_command"] = json!(format!(
            "mima read {} --json",
            out["report_id"].as_str().unwrap_or_default()
        ));
        Ok(out)
    }
}
