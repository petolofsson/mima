use super::*;
use regex::Regex;
use std::io::Read;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};
use store::{id, now, required};

fn optional(s: Option<&str>) -> Option<&str> {
    s.map(str::trim).filter(|v| !v.is_empty())
}

pub(super) fn checked_id(raw: &str, prefix: &str) -> Result<String> {
    let value = raw.trim().to_ascii_lowercase();
    let valid = value
        .strip_prefix(prefix)
        .and_then(|v| v.strip_prefix('_'))
        .and_then(|v| uuid::Uuid::parse_str(v).ok())
        .is_some_and(|u| {
            u.get_version_num() == 4
                && u.get_variant() == uuid::Variant::RFC4122
                && value == format!("{prefix}_{u}")
        });
    if !valid {
        return Err(Error::Invalid(format!("invalid {prefix} id")));
    }
    Ok(value)
}
impl Mima {
    pub fn implement_with_command(
        &mut self,
        decision: &str,
        repo: &str,
        change: &str,
        notes: Option<&str>,
        actor: &str,
        cmd: Option<&str>,
    ) -> Result<Value> {
        let decision = checked_id(decision, "dec")?;
        let (repo, change, actor) = (required(repo)?, required(change)?, required(actor)?);
        let (notes, cmd) = (optional(notes), optional(cmd));
        let key = id("imp");
        let tx = self
            .db
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let created = now(&tx)?;
        if tx.execute("INSERT INTO implementations(id,decision_id,repo,change_ref,verify_cmd,notes,created_at,created_by)
                SELECT ?,id,?,?,?,?,?,? FROM decisions WHERE id=?",params![key,repo,change,cmd,notes,created,actor,decision])?!=1{
            return Err(Error::Missing(decision))
        }
        tx.commit()?;
        let mut out = json!({"implementation_id":key,"decision_id":decision,"repo":repo,"change_ref":change,"notes":notes,"verification_status":"pending","created_at":created,"created_by":actor});
        if let Some(cmd) = cmd {
            out["verify_cmd"] = json!(cmd)
        }
        Ok(out)
    }

    pub(crate) fn verify_with_proof(
        &mut self,
        implementation: &str,
        status: &str,
        notes: Option<&str>,
        actor: &str,
        proof: Option<Value>,
    ) -> Result<Value> {
        if !matches!(status, "pass" | "fail" | "partial") {
            return Err(Error::Invalid("invalid verification status".into()));
        }
        let implementation = checked_id(implementation, "imp")?;
        let actor = required(actor)?;
        let notes = optional(notes);
        let key = id("ver");
        let tx = self
            .db
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let decision: String = tx
            .query_row(
                "SELECT decision_id FROM implementations WHERE id=?",
                [&implementation],
                |r| r.get(0),
            )
            .optional()?
            .ok_or_else(|| Error::Missing(implementation.clone()))?;
        let date = now(&tx)?;
        tx.execute("INSERT INTO verifications(id,implementation_id,status,notes,proof_json,verified_at,verified_by) VALUES(?,?,?,?,?,?,?)",params![key,implementation,status,notes,proof.as_ref().map(Value::to_string),date,actor])?;
        tx.commit()?;
        let mut out = json!({"verification_id":key,"decision_id":decision,"implementation_id":implementation,"status":status,"notes":notes,"verified_at":date,"verified_by":actor});
        if let Some(proof) = proof {
            test_references(&mut out, field(&proof, "command"));
            out["proof"] = proof;
            sanitize(&mut out);
            out = evidence(out);
        }
        Ok(out)
    }

    /// CLI only. None means the user explicitly selected --run-saved.
    pub fn run_check(
        &mut self,
        implementation: &str,
        cmd: Option<&str>,
        notes: Option<&str>,
        actor: &str,
    ) -> Result<Value> {
        let implementation = checked_id(implementation, "imp")?;
        required(actor)?;
        let saved: Option<String> = self
            .db
            .query_row(
                "SELECT verify_cmd FROM implementations WHERE id=?",
                [&implementation],
                |r| r.get(0),
            )
            .optional()?
            .ok_or_else(|| Error::Missing(implementation.clone()))?;
        let command = cmd.or(saved.as_deref()).ok_or_else(|| {
            Error::Invalid("no saved --verify-cmd, pass --run CMD or --status".into())
        })?;
        if command.trim().is_empty() || command.contains('\0') {
            return Err(Error::Invalid(
                "verification command must be nonblank and contain no NUL bytes".into(),
            ));
        }
        if self.db.is_readonly("main")? {
            return Err(Error::Conflict("library is read-only".into()));
        }
        self.db
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?
            .commit()?;
        let start = Instant::now();
        let (code, stdout, stderr) = execute(
            Command::new("/bin/sh").arg("-c").arg(command),
            Duration::from_secs(600),
        )?;
        let ms = start.elapsed().as_secs_f64() * 1000.;
        let text = format!("{stdout}\n{stderr}")
            .replace("\r\n", "\n")
            .replace('\r', "\n");
        let combined = text.trim();
        let start = combined
            .char_indices()
            .rev()
            .nth(2999)
            .map_or(0, |(index, _)| index);
        let mut tail = json!(&combined[start..]);
        sanitize(&mut tail);
        let mut proof = json!({"command":command,"exit_code":code,"duration_ms":ms.round() as u64,"output_tail":tail});
        if let Some(head) = git(&["rev-parse", "--short", "HEAD"]).filter(|s| !s.trim().is_empty())
        {
            proof["git_head"] = json!(head.trim());
            if let Some(tracked) = git(&["status", "--porcelain", "-uno"]) {
                proof["git_dirty"] = json!(!tracked.trim().is_empty())
            }
            if let Some(all) = git(&["status", "--porcelain"]) {
                let count = all.lines().filter(|l| l.starts_with("?? ")).count();
                if count > 0 {
                    proof["git_untracked"] = json!(count)
                }
            }
        }
        self.verify_with_proof(
            &implementation,
            if code == 0 { "pass" } else { "fail" },
            notes,
            actor,
            Some(proof),
        )
    }
}
fn git(args: &[&str]) -> Option<String> {
    let (code, out, _) = execute(Command::new("git").args(args), Duration::from_secs(3)).ok()?;
    (code == 0).then_some(out)
}

// Both streams must drain concurrently, even when a test logs much more than fits in a pipe.
fn drain(mut pipe: impl Read) -> std::io::Result<String> {
    let mut buffer = [0; 8192];
    let mut tail = Vec::new();
    loop {
        let n = pipe.read(&mut buffer)?;
        if n == 0 {
            break;
        }
        tail.extend_from_slice(&buffer[..n]);
        if tail.len() > 65536 {
            tail.drain(..32768);
        }
    }
    Ok(String::from_utf8_lossy(&tail).into_owned())
}
fn execute(cmd: &mut Command, timeout: Duration) -> Result<(i32, String, String)> {
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        // SAFETY: setsid is async-signal-safe and creates a fresh session before exec.
        unsafe {
            cmd.pre_exec(|| {
                if libc::setsid() == -1 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
    }
    let mut child = cmd.stdout(Stdio::piped()).stderr(Stdio::piped()).spawn()?;
    let stdout = child.stdout.take().unwrap();
    let stderr = child.stderr.take().unwrap();
    let out = thread::spawn(move || drain(stdout));
    let err = thread::spawn(move || drain(stderr));
    let start = Instant::now();
    loop {
        if out.is_finished()
            && err.is_finished()
            && let Some(status) = child.try_wait()?
        {
            #[cfg(unix)]
            let code = {
                use std::os::unix::process::ExitStatusExt;
                status
                    .code()
                    .unwrap_or_else(|| -status.signal().unwrap_or(1))
            };
            #[cfg(not(unix))]
            let code = status.code().unwrap_or(-1);
            let join = |handle: thread::JoinHandle<std::io::Result<String>>| {
                handle
                    .join()
                    .map_err(|_| std::io::Error::other("output reader failed"))?
            };
            return Ok((code, join(out)?, join(err)?));
        }
        if start.elapsed() >= timeout {
            // The unreaped child owns a new process group. Terminate descendants holding the pipes too.
            #[cfg(unix)]
            unsafe {
                libc::killpg(child.id() as i32, libc::SIGKILL);
            }
            let _ = child.kill();
            child.wait()?;
            return Ok((
                124,
                format!("timed out after {}s", timeout.as_secs()),
                String::new(),
            ));
        }
        thread::sleep(Duration::from_millis(5))
    }
}

// Report literal targets only. Never infer test execution from output or shell scripts.
pub(crate) fn test_references(out: &mut Value, cmd: &str) {
    if cmd.contains(|c: char| ";&|<>#$`\\*?{}\r\n".contains(c)) {
        return;
    }
    let mut args = Vec::new();
    let mut word = String::new();
    let mut quote = None;
    for ch in cmd.chars() {
        if quote == Some(ch) {
            quote = None
        } else if quote.is_none() && matches!(ch, '\'' | '"') {
            quote = Some(ch)
        } else if quote.is_none() && ch.is_ascii_whitespace() {
            if !word.is_empty() {
                args.push(std::mem::take(&mut word))
            }
        } else {
            word.push(ch)
        }
    }
    if quote.is_some() {
        return;
    }
    if !word.is_empty() {
        args.push(word)
    }
    let mut args = args.iter().map(String::as_str).collect::<Vec<_>>();
    if args.starts_with(&["uv", "run"]) {
        args.drain(..2);
    }
    let Some(program) = args.first() else { return };
    let mut rest = &args[1..];
    let target = if Regex::new(r"^(?:.*/)?python(?:3(?:\.\d+)?)?$")
        .unwrap()
        .is_match(program)
    {
        rest = rest.strip_prefix(&["-B"]).unwrap_or(rest);
        let ["-m", tool @ ("pytest" | "unittest"), more @ ..] = rest else {
            return;
        };
        rest = more;
        *tool
    } else if program.rsplit('/').next() == Some("pytest") {
        "pytest"
    } else {
        return;
    };
    let pattern = Regex::new(if target == "unittest" {
        r"^(?:\w+\.){2,}test_\w+$"
    } else {
        r"^[\w./ -]+\.py::(?:\w+::)*test\w*(?:\[[\w. /+-]+\])?$"
    })
    .unwrap();
    let option = Regex::new(r"^(?:-[qvx]+|--quiet|--verbose|--disable-warnings|--)$").unwrap();
    let mut refs = Vec::new();
    for &arg in rest {
        if option.is_match(arg) {
            continue;
        }
        if arg.starts_with('-')
            || (arg.contains('[')
                && !cmd.contains(&format!("'{arg}'"))
                && !cmd.contains(&format!("\"{arg}\"")))
        {
            return;
        }
        if arg.chars().count() <= 256 && pattern.is_match(arg) && !refs.contains(&arg) {
            refs.push(arg)
        }
    }
    if refs.len() > 5 {
        out["more_test_refs"] = json!(refs.len() - 5);
        refs.truncate(5)
    }
    if !refs.is_empty() {
        out["test_refs"] = json!(refs)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_explicit_targets() {
        let mut v = json!({});
        for cmd in [
            "pytest -k a.py::test_fake",
            "pytest a.py::test_fake | true",
            "pytest a.py::test_fake[en]",
            "echo pytest a.py::test_fake",
            "pytest 'a.py::test_fake",
        ] {
            test_references(&mut v, cmd);
            assert_eq!(v, json!({}));
        }
        test_references(
            &mut v,
            "uv run pytest -q 'a.py::test_real[en]' b.py::test_next b.py::test_next",
        );
        assert_eq!(
            v,
            json!({"test_refs":["a.py::test_real[en]","b.py::test_next"]})
        );
        test_references(
            &mut v,
            "python3 -B -m unittest -v tests.invoice.Case.test_works",
        );
        assert_eq!(v["test_refs"], json!(["tests.invoice.Case.test_works"]));
    }
    #[cfg(unix)]
    #[test]
    fn timeout_includes_descendants() {
        let (code, message, _) = execute(
            Command::new("sh").args(["-c", "sleep 5 &"]),
            Duration::from_millis(50),
        )
        .unwrap();
        assert_eq!(code, 124);
        assert!(message.contains("timed out"));
    }
}
