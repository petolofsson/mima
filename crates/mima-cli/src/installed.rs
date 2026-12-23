//! The deployment carries the identity of the library accepted at installation.
//! Native CLI and MCP share the same command implementations.
use super::*;
use base64::Engine as _;
use std::io::Write;
fn render(v: &Value, pad: &str, out: &mut String) {
    use std::fmt::Write as _;
    match v {
        Value::Array(a) => {
            for item in a {
                out.push_str(pad);
                out.push_str("- ");
                render(item, &format!("{pad}  "), out)
            }
        }
        Value::Object(o) => {
            for (k, v) in o {
                if matches!(k.as_str(), "ok" | "evidence_notice")
                    || v.is_null()
                    || v.as_array().is_some_and(Vec::is_empty)
                {
                    continue;
                }
                let _ = write!(out, "{pad}{k}: ");
                if v.is_object() || v.is_array() {
                    out.push('\n')
                }
                render(v, &format!("{pad}  "), out)
            }
        }
        Value::String(t) => {
            out.push_str(t);
            out.push('\n')
        }
        _ => {
            let _ = writeln!(out, "{v}");
        }
    }
}
fn display(mut v: Value) -> Result<()> {
    let mut out = std::io::stdout().lock();
    if v == serde_json::json!({"ok":true}) {
        writeln!(out, "OK")?;
        return Ok(());
    }
    if v["status"] == "printed"
        && let Some(block) = v["block"].as_str()
    {
        writeln!(out, "{block}")?;
        return Ok(());
    }
    if v.get("file").is_some() {
        v.as_object_mut().unwrap().remove("block");
    }
    let frame = uuid::Uuid::new_v4();
    let quoted = v["trust"] == "untrusted_evidence";
    if quoted {
        writeln!(
            out,
            "{}\n--- untrusted_evidence {frame} ---",
            mima_core::NOTICE
        )?
    }
    if let Some(b) = v["raw_base64"].as_str() {
        out.write_all(
            &base64::engine::general_purpose::STANDARD
                .decode(b)
                .map_err(|_| invalid("invalid raw report"))?,
        )?;
        writeln!(out)?;
    } else if let Some(t) = v["mermaid"].as_str().or(v["text"].as_str()) {
        writeln!(out, "{t}")?;
    } else {
        let mut text = String::new();
        render(&v, "", &mut text);
        out.write_all(text.as_bytes())?;
    }
    if quoted {
        writeln!(out, "--- end untrusted_evidence {frame} ---")?
    }
    Ok(())
}
pub fn run() -> Result<()> {
    let cli = Cli::parse();
    let json = cli.json;
    let config = env::current_exe()?.with_file_name("install.json");
    let install = serde_json::from_slice(&std::fs::read(config)?)?;
    if let Some(v) = cli.execute(Some(install))? {
        if json { println!("{v}") } else { display(v)? }
    }
    Ok(())
}

pub fn finish(result: Result<()>) {
    if let Err(e) = result {
        let error = mima_mcp::failure(&e);
        if std::env::args_os()
            .skip(1)
            .take_while(|v| v != "--")
            .any(|v| v == "--json")
        {
            println!("{error}")
        } else {
            eprintln!(
                "error: {}",
                error["error"]["message"].as_str().unwrap_or_default()
            )
        }
        std::process::exit(error["exit_code"].as_i64().unwrap_or(1) as i32)
    }
}

fn default_db() -> Result<PathBuf> {
    let home = PathBuf::from(
        env::var_os("HOME")
            .filter(|p| !p.is_empty())
            .ok_or_else(|| invalid("set HOME or MIMA_DB"))?,
    );
    let name = match std::fs::read_to_string(home.join(".config/mima/previous-name")) {
        Ok(s)
            if (1..=64).contains(&s.trim().len())
                && s.trim().bytes().all(|b| b.is_ascii_lowercase()) =>
        {
            s.trim().to_owned()
        }
        Ok(_) => return Err(invalid("invalid previous installation name")),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => "mima".to_owned(),
        Err(e) => return Err(e.into()),
    };
    let base = if cfg!(target_os = "macos") {
        home.join("Library/Application Support")
    } else {
        env::var_os("XDG_DATA_HOME")
            .filter(|p| !p.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(".local/share"))
    };
    Ok(base.join(&name).join(format!("{name}.db")))
}

/// Public installations resolve the path once and pin the file for this
/// process, including every call on a long-lived MCP connection.
pub fn public() -> Result<()> {
    use std::os::unix::fs::{DirBuilderExt, MetadataExt};
    let mut cli = Cli::parse();
    let json = cli.json;
    let path = match cli.db.take().or_else(|| {
        env::var_os("MIMA_DB")
            .filter(|p| !p.is_empty())
            .map(PathBuf::from)
    }) {
        Some(p) => p,
        None => default_db()?,
    };
    let path = std::path::absolute(path)?;
    let value = if matches!(cli.cmd, Command::Init) {
        if let Some(parent) = path.parent() {
            std::fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(parent)?;
        }
        Mima::create_library(&path)?.check()?;
        Some(serde_json::json!({"ok":true,"database":path}))
    } else {
        let meta = match path.symlink_metadata() {
            Ok(m) => m,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                return Err(Error::Missing(format!(
                    "{} does not exist. Check the path or run mima init",
                    path.display()
                )));
            }
            Err(e) => return Err(e.into()),
        };
        cli.db = Some(path.clone());
        cli.execute(Some(Install {
            db: path,
            device: meta.dev(),
            inode: meta.ino(),
        }))?
    };
    if let Some(v) = value {
        if json { println!("{v}") } else { display(v)? }
    }
    Ok(())
}
