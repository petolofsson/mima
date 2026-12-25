use super::*;
use sha2::{Digest, Sha256};
use std::fs;
impl Mima {
    // A sandbox without permission to create SQLite's WAL sidecars may still
    // read a checkpointed library. Never ignore an outstanding journal.
    pub(super) fn immutable(path: &Path) -> Result<Self> {
        let path = path.canonicalize()?;
        let clean = || -> Result<()> {
            for suffix in ["-wal", "-journal"] {
                let mut file = path.as_os_str().to_owned();
                file.push(suffix);
                match fs::metadata(file) {
                    Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
                    Ok(m) if m.len() == 0 => (),
                    _ => {
                        return Err(Error::Conflict(
                            "read-only access requires a checkpointed library".into(),
                        ));
                    }
                }
            }
            Ok(())
        };
        clean()?;
        let mut uri = String::from("file:");
        use std::fmt::Write;
        for b in path.as_os_str().as_encoded_bytes() {
            if *b == b'/' {
                uri.push('/')
            } else {
                write!(uri, "%{b:02x}").unwrap()
            }
        }
        uri.push_str("?immutable=1");
        let db = Self::validate_connection(Connection::open_with_flags(
            uri,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
        )?)?;
        clean()?;
        Ok(db)
    }
    fn counts(&self) -> Result<Value> {
        let mut counts = json!({});
        for table in [
            "requests",
            "reports",
            "decisions",
            "implementations",
            "verifications",
            "search_items",
        ] {
            counts[table] = json!(self.db.query_row(
                &format!("SELECT count(*) FROM {table}"),
                [],
                |r| r.get::<_, i64>(0)
            )?);
        }
        Ok(counts)
    }
    pub fn backup_info(&self, dest: &Path) -> Result<Value> {
        let dest = std::path::absolute(dest)?;
        self.backup(&dest)?;
        let mut hash = Sha256::new();
        let size = std::io::copy(&mut fs::File::open(&dest)?, &mut hash)?;
        Ok(
            json!({"backup":dest,"bytes":size,"sha256":format!("{:x}",hash.finalize()),"schema_version":6,"integrity":"ok","counts":Self::open(&dest)?.counts()?}),
        )
    }
    #[cfg(unix)]
    pub fn restore_installed(&mut self, source: &Path) -> Result<Value> {
        use rusqlite::backup::{Backup, StepResult};
        use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
        let path = Path::new(
            self.db
                .path()
                .ok_or_else(|| Error::Invalid("file database required".into()))?,
        )
        .to_path_buf();
        let src = source.canonicalize()?;
        let a = src.metadata()?;
        let b = path.metadata()?;
        if (a.dev(), a.ino()) == (b.dev(), b.ino())
            || !self.db.is_autocommit()
            || self
                .db
                .prepare("SELECT 1 FROM meta WHERE key='rust_scratch'")?
                .exists([])?
        {
            return Err(Error::Conflict(
                "restore requires a distinct backup and an installed destination".into(),
            ));
        }
        // Older versions can still have a listener writing to this library.
        let mut lock = path.as_os_str().to_owned();
        lock.push(".listen.lock");
        let guard = fs::OpenOptions::new()
            .append(true)
            .create(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(lock)?;
        guard
            .try_lock()
            .map_err(|_| Error::Conflict("stop the clipboard listener before restore".into()))?;
        let stage = path.with_file_name(format!(".restore-{}.tmp", uuid::Uuid::new_v4()));
        Self::open(&src)?.backup(&stage)?;
        let result = (|| {
            let snapshot = Self::open(&stage)?;
            // Match open_installed before replacing the only writable library.
            if !snapshot
                .db
                .prepare(
                    "SELECT 1 FROM meta WHERE key='schema_version' AND value='6'
                     AND NOT EXISTS(SELECT 1 FROM meta WHERE key='rust_scratch')",
                )?
                .exists([])?
            {
                return Err(Error::Conflict("incompatible installation backup".into()));
            }
            let counts = snapshot.counts()?;
            let saved = path.with_extension(format!("{}.bak", uuid::Uuid::new_v4()));
            // Exclusive mode retains the lock after ROLLBACK. Without it a
            // writer could commit between the safety copy and replacement.
            let timeout: u32 = self.db.query_row("PRAGMA busy_timeout", [], |r| r.get(0))?;
            let install = (|| {
                self.db
                    .execute_batch("PRAGMA busy_timeout=0; PRAGMA locking_mode=EXCLUSIVE")?;
                self.db
                    .execute_batch("BEGIN EXCLUSIVE; ROLLBACK;")
                    .map_err(|e| match e.sqlite_error_code() {
                        Some(
                            rusqlite::ErrorCode::DatabaseBusy | rusqlite::ErrorCode::DatabaseLocked,
                        ) => Error::Conflict(
                            "library in use, close other connections before restoring".into(),
                        ),
                        _ => Error::Sql(e),
                    })?;
                self.backup(&saved)?;
                // A single SQLite backup step commits all pages or rolls back.
                let backup = Backup::new(&snapshot.db, &mut self.db)?;
                if !matches!(backup.step(-1)?, StepResult::Done) {
                    return Err(Error::Conflict("database busy during restore".into()));
                }
                Ok(())
            })();
            // NORMAL releases retained locks on the next database access.
            let reset = self
                .db
                .execute_batch(&format!(
                    "PRAGMA busy_timeout={timeout}; PRAGMA locking_mode=NORMAL; SELECT count(*) FROM meta;"
                ));
            install?;
            reset?;
            Ok(
                json!({"restored":path,"from":src,"previous_db_saved_as":saved,"schema_version":6,"integrity":"ok","counts":counts}),
            )
        })();
        let _ = fs::remove_file(stage);
        result
    }
}
