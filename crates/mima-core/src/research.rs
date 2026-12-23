use super::*;
use crate::store::{Entry, id, index_decision, now, required, slug};
use regex::Regex;
use rusqlite::{TransactionBehavior, params};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::sync::LazyLock;

fn scope(project: Option<&str>) -> Result<&'static str> {
    if let Some(p) = project {
        slug(p)?;
        Ok("project")
    } else {
        Ok("personal")
    }
}
fn sections(text: &str) -> Vec<(usize, usize, String)> {
    let mut out = vec![];
    let mut fence = None;
    let mut start = 0;
    for line in text.split_inclusive('\n') {
        let offset = start;
        start += line.chars().count();
        let s = line.trim_start_matches(' ');
        if line.len() - s.len() > 3 {
            continue;
        }
        if let Some(c @ ('~' | '`')) = s.chars().next() {
            let len = s.chars().take_while(|x| *x == c).count();
            if len >= 3 {
                match fence {
                    None => fence = Some((c, len)),
                    Some((a, n))
                        if a == c && n <= len && s.trim_end().trim_matches(c).is_empty() =>
                    {
                        fence = None
                    }
                    _ => {}
                }
                continue;
            }
        }
        if fence.is_some() {
            continue;
        }
        static HEADING: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r"^(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*\r?$").unwrap());
        if let Some(h) = HEADING.captures(s.trim_end_matches('\n'))
            && !h[2].trim().is_empty()
        {
            out.push((offset, h[1].len(), format!("{} {}", &h[1], h[2].trim())))
        }
    }
    out
}
fn add_sections(
    db: &Connection,
    key: &str,
    text: &str,
    project: Option<&str>,
    date: &str,
) -> Result<()> {
    let mut previous = db
        .prepare("SELECT char_offset FROM report_sections WHERE report_id=?")?
        .query_map([key], |r| r.get::<_, usize>(0))?
        .collect::<rusqlite::Result<HashSet<_>>>()?;
    let mut list = sections(text);
    if list.is_empty() {
        list.push((0, 0, String::new()))
    }
    let chars: Vec<_> = text.chars().collect();
    for (i, (off, level, h)) in list.iter().enumerate() {
        let end = list.get(i + 1).map_or(chars.len(), |r| r.0);
        let body = chars[*off..end].iter().collect::<String>();
        let node = format!("sec:{key}:{off}");
        let unchanged = previous.remove(off) && db.prepare(
            "SELECT 1 FROM report_sections WHERE report_id=? AND char_offset=? AND heading=? AND body=?"
        )?.exists(params![key,off,h,body.trim()])?;
        if !unchanged {
            invalidate_vector(db, &node)?;
        }
        let row: i64=db.query_row(
            "INSERT INTO report_sections(report_id,heading,level,char_offset,body) VALUES(?,?,?,?,?)
             ON CONFLICT(report_id,char_offset) DO UPDATE SET heading=excluded.heading,level=excluded.level,body=excluded.body RETURNING id",
            params![key,h,level,off,body.trim()], |r|r.get(0))?;
        db.execute("DELETE FROM sections_fts WHERE rowid=?", [row])?;
        db.execute(
            "INSERT INTO sections_fts(rowid,heading,body) VALUES(?,?,?)",
            params![row, h, body.trim()],
        )?;
        db.execute("INSERT INTO graph_nodes(node_key,node_type,scope,project_slug,weight,updated_at) VALUES(?,'section',?,?,0.9,?)
            ON CONFLICT(node_key) DO UPDATE SET scope=excluded.scope,project_slug=excluded.project_slug,node_type='section',weight=0.9",params![node,scope(project)?,project,date])?;
        db.execute(
            "INSERT OR IGNORE INTO graph_edges(src_key,dst_key,kind) VALUES(?,?,'has_section')",
            [key, &node],
        )?;
    }
    for off in previous {
        db.execute("DELETE FROM sections_fts WHERE rowid IN (SELECT id FROM report_sections WHERE report_id=? AND char_offset=?)",params![key,off])?;
        db.execute(
            "DELETE FROM report_sections WHERE report_id=? AND char_offset=?",
            params![key, off],
        )?;
    }
    Ok(())
}
// Import, review and repair must derive identical text from the source record.
fn index_report(db: &Connection, key: &str, with_sections: bool) -> Result<()> {
    let mut stmt = db.prepare(
        "SELECT r.project_slug,r.raw_bytes,r.source_filename,r.review_state,r.digest_json,
                r.imported_at,r.reviewed_at,q.question,r.content_sha256
         FROM reports r LEFT JOIN requests q ON q.id=r.request_id AND q.scope_type=r.scope_type
            AND q.project_slug IS r.project_slug WHERE r.id=?",
    )?;
    let mut rows = stmt.query([key])?;
    let row = rows.next()?.ok_or_else(|| Error::Missing(key.into()))?;
    let project = row.get::<_, Option<String>>(0)?;
    let bytes = row
        .get_ref(1)?
        .as_blob()
        .map_err(|_| Error::Invalid("invalid report bytes".into()))?;
    if format!("{:x}", Sha256::digest(bytes)) != row.get::<_, String>(8)? {
        return Err(Error::Conflict("report checksum mismatch".into()));
    }
    let raw = String::from_utf8_lossy(bytes);
    let text = raw.strip_prefix('\u{feff}').unwrap_or(&raw);
    let filename = row.get::<_, Option<String>>(2)?;
    let reviewed = row.get::<_, String>(3)? == "reviewed";
    let digest: Value =
        serde_json::from_str(row.get::<_, Option<String>>(4)?.as_deref().unwrap_or("{}"))?;
    let imported = row.get::<_, String>(5)?;
    let reviewed_at = row.get::<_, Option<String>>(6)?;
    let title = row.get::<_, Option<String>>(7)?.unwrap_or_else(|| {
        sections(&plain(text).join("\n"))
            .first()
            .map(|(_, _, h)| truncate(h.trim_start_matches('#').trim(), 160))
            .or(filename)
            .unwrap_or_else(|| format!("Report {key}"))
    });
    let (summary, mut tags) = metadata(text);
    if let Some(items) = digest["tags"].as_array().filter(|v| !v.is_empty()) {
        tags = serde_json::from_value(Value::Array(items.clone()))?;
    }
    let body;
    let indexed = if reviewed {
        let mut parts = vec![];
        if let Some(s) = digest["summary"]
            .as_str()
            .filter(|s| !s.is_empty())
            .or(summary.as_deref())
        {
            parts.push(s);
        }
        for field in ["findings", "uncertainties", "citations"] {
            if let Some(items) = digest[field].as_array() {
                parts.extend(items.iter().filter_map(Value::as_str));
            }
        }
        body = parts.join("\n");
        body.as_str()
    } else {
        text
    };
    Entry {
        key,
        kind: if reviewed {
            "finding"
        } else {
            "unreviewed_report"
        },
        project: project.as_deref(),
        date: reviewed_at.as_deref().unwrap_or(&imported),
        title: &title,
        body: indexed,
        tags: &tags,
        trust: if reviewed {
            "reviewed_digest"
        } else {
            "untrusted_evidence"
        },
    }
    .index(db)?;
    if with_sections {
        add_sections(db, key, text, project.as_deref(), &imported)?;
    }
    Ok(())
}

pub(crate) fn repair_indexes(db: &Connection, full: bool) -> Result<()> {
    // Collect keys before updating the tables used to select them.
    let keys = |sql: &str| -> Result<Vec<String>> {
        Ok(db
            .prepare(sql)?
            .query_map([full], |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?)
    };
    let reports=keys("SELECT r.id FROM reports r
        LEFT JOIN search_items i ON i.item_key=r.id LEFT JOIN graph_nodes g ON g.node_key=r.id
        WHERE ? OR i.rowid IS NULL OR g.node_key IS NULL
          OR NOT EXISTS(SELECT 1 FROM search_fts WHERE rowid=i.rowid)
          OR NOT EXISTS(SELECT 1 FROM report_sections WHERE report_id=r.id)
          OR EXISTS(SELECT 1 FROM report_sections s LEFT JOIN graph_nodes n
             ON n.node_key='sec:'||s.report_id||':'||s.char_offset
             WHERE s.report_id=r.id AND (n.node_key IS NULL OR NOT EXISTS(SELECT 1 FROM sections_fts WHERE rowid=s.id)))")?;
    for key in &reports {
        index_report(db, key, true)?;
    }
    let decisions = keys(
        "SELECT d.id FROM decisions d
        LEFT JOIN search_items i ON i.item_key=d.id LEFT JOIN graph_nodes g ON g.node_key=d.id
        WHERE ? OR i.rowid IS NULL OR g.node_key IS NULL
        OR NOT EXISTS(SELECT 1 FROM search_fts WHERE rowid=i.rowid)",
    )?;
    for key in decisions {
        index_decision(db, &key)?;
    }
    if full {
        db.execute_batch("DELETE FROM graph_edges WHERE kind IN ('supersedes','cites');
            INSERT INTO graph_edges(src_key,dst_key,kind) SELECT id,supersedes_decision_id,'supersedes' FROM decisions WHERE supersedes_decision_id IS NOT NULL;
            INSERT INTO graph_edges(src_key,dst_key,kind) SELECT decision_id,report_id,'cites' FROM decision_evidence WHERE report_id IS NOT NULL;
            DELETE FROM search_fts WHERE rowid NOT IN (SELECT rowid FROM search_items);
            DELETE FROM sections_fts WHERE rowid NOT IN (SELECT id FROM report_sections);")?;
    }
    if full || !reports.is_empty() {
        db.execute_batch("DELETE FROM graph_nodes WHERE node_type='section'
            AND node_key NOT IN (SELECT 'sec:'||report_id||':'||char_offset FROM report_sections);
            DELETE FROM graph_edges WHERE (src_key LIKE 'sec:%' AND src_key NOT IN (SELECT node_key FROM graph_nodes))
                OR (dst_key LIKE 'sec:%' AND dst_key NOT IN (SELECT node_key FROM graph_nodes));")?;
    }
    Ok(())
}

fn clean_tags(values: impl Iterator<Item = String>) -> Vec<String> {
    let mut used = HashSet::new();
    values
        .map(|s| retrieval::tag(&s))
        .filter(|t| !t.is_empty() && used.insert(t.clone()))
        .take(8)
        .collect()
}
#[path = "capture.rs"]
mod capture;
use base64::{Engine as _, engine::general_purpose::STANDARD};
use capture::{MAX, echo, markers, plain, preview};

fn label(p: Option<&str>) -> String {
    p.map_or_else(|| "general".into(), |p| format!("project:{p}"))
}
fn truncate(s: &str, n: usize) -> String {
    if s.chars().nth(n).is_some() {
        format!("{}…", s.chars().take(n - 1).collect::<String>().trim_end())
    } else {
        s.into()
    }
}
pub(crate) fn excerpt(text: &str) -> String {
    shorten(&plain(text).join(" "), 280)
}
pub(crate) fn metadata(text: &str) -> (Option<String>, Vec<String>) {
    let (mut summary, mut tags) = (None, vec![]);
    for line in text.lines() {
        if let Some((is_summary, val)) = capture::meta(line)
            && !val.is_empty()
            && !val.starts_with('<')
        {
            if is_summary {
                summary = Some(truncate(&val, 300));
            } else {
                let t = clean_tags(val.split([',', ';']).map(String::from));
                if !t.is_empty() {
                    tags = t
                }
            }
        }
    }
    (summary, tags)
}
fn scope_tags(db: &Connection, p: Option<&str>) -> Result<Vec<String>> {
    Ok(db.prepare("SELECT j.value FROM search_items i,json_each(i.tags_json) j WHERE i.scope=? AND i.project_slug IS ? GROUP BY j.value ORDER BY count(*) DESC,j.value LIMIT 12")?.query_map(params![scope(p)?,p],|r|r.get(0))?.collect::<rusqlite::Result<_>>()?)
}
fn ready(prompt: &str, key: &str, tags: &[String]) -> String {
    let mut text = include_str!("prompt.txt").replace("{REQUEST}", key);
    if !tags.is_empty() {
        text = text.replace(
            "comma-separated>",
            &format!(
                "comma-separated; reuse where they fit: {}>",
                tags.join(", ")
            ),
        )
    }
    text.replacen("{PROMPT}", prompt.trim_matches('\n'), 1)
}
fn stems(text: &str) -> HashSet<String> {
    retrieval::words(text)
        .iter()
        .map(|s| s.chars().take(5).collect())
        .collect()
}
impl Mima {
    fn researched(&self, project: Option<&str>, question: &str) -> Result<Vec<Value>> {
        let terms = stems(question);
        if terms.is_empty() {
            return Ok(vec![]);
        }
        let result = self.search(
            &Search {
                query: question.into(),
                scope: Some(
                    if project.is_some() {
                        "project"
                    } else {
                        "general"
                    }
                    .into(),
                ),
                project: project.map(String::from),
                limit: 30,
                ..Default::default()
            },
            None,
        )?;
        let mut earlier = vec![];
        for h in result["items"].as_array().into_iter().flatten() {
            let mut text = ["title_or_question", "summary", "choice"]
                .iter()
                .filter_map(|k| h[*k].as_str())
                .collect::<Vec<_>>();
            text.extend(
                h["tags"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(Value::as_str),
            );
            let common = terms.intersection(&stems(&text.join(" "))).count();
            if common >= terms.len().min(2) && common * 5 >= terms.len() * 3 {
                let mut entry = json!({});
                for k in [
                    "id",
                    "item_type",
                    "date",
                    "title_or_question",
                    "summary",
                    "trust",
                ] {
                    entry[k] = h[k].clone()
                }
                earlier.push(entry);
                if earlier.len() == 3 {
                    break;
                }
            }
        }
        Ok(earlier)
    }
    pub fn ask(&mut self, project: Option<&str>, prompt: &str, actor: &str) -> Result<Value> {
        let mut out = self.register(project, prompt, None, actor)?;
        out["copied"] = json!(false);
        Ok(out)
    }
    pub fn ask_with(
        &mut self,
        project: Option<&str>,
        text: &str,
        question: Option<&str>,
        copy: bool,
        actor: &str,
    ) -> Result<Value> {
        let mut out = self.register(project, text, question, actor)?;
        out["listening"] = json!(self.start_listener(actor));
        if copy {
            let tool = capture::copy(out["paste_ready_prompt"].as_str().unwrap());
            out["copy_tool"] = json!(tool);
            out["copied"] = json!(tool.is_some());
            if tool.is_none() {
                out["warnings"] = json!([
                    "no clipboard tool found (tried wl-copy, xclip, xsel, pbcopy); copy the prompt manually"
                ])
            }
        }
        Ok(out)
    }
    fn register(
        &mut self,
        project: Option<&str>,
        prompt: &str,
        question: Option<&str>,
        actor: &str,
    ) -> Result<Value> {
        let kind = scope(project)?;
        required(prompt)?;
        let date = now(&self.db)?;
        let title = question
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from)
            .unwrap_or_else(|| {
                truncate(
                    prompt
                        .lines()
                        .map(|l| l.trim().trim_start_matches('#').trim())
                        .find(|s| !s.is_empty())
                        .unwrap_or("Untitled research request"),
                    120,
                )
            });
        let tags = scope_tags(&self.db, project)?;
        let earlier = self.researched(project, &title)?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let key = loop {
            let alphabet = b"23456789abcdefghjkmnpqrstuvwxyz";
            let suffix: String = uuid::Uuid::new_v4()
                .as_bytes()
                .iter()
                .rev()
                .take(8)
                .map(|&b| alphabet[b as usize % alphabet.len()] as char)
                .collect();
            let key = format!("req_{suffix}");
            if !tx
                .prepare("SELECT 1 FROM requests WHERE id=?")?
                .exists([&key])?
            {
                break key;
            }
        };
        tx.execute("INSERT INTO requests(id,scope_type,project_slug,question,prompt_text,created_at,created_by) VALUES(?,?,?,?,?,?,?)",params![key,kind,project,title,prompt,date,required(actor)?])?;
        Entry {
            key: &key,
            kind: "request",
            project,
            date: &date,
            title: &title,
            body: prompt,
            tags: &[],
            trust: "owner_record",
        }
        .index(&tx)?;
        tx.commit()?;
        Ok(
            json!({"request_id":key,"scope":label(project),"project_slug":project,"created_at":date,"question":title,"marker_line":format!("Mima-Request-Start: {key}"),"end_marker_line":format!("Mima-Request-End: {key}"),"reuse_tags":tags,"researched_before":earlier,"paste_ready_prompt":ready(prompt,&key,&tags)}),
        )
    }
    pub fn read_request(&self, key: &str) -> Result<Value> {
        let mut out=self.db.query_row("SELECT id,project_slug,question,prompt_text,created_at,created_by,ingestion_state FROM requests WHERE id=?",[key],object).optional()?.ok_or_else(||Error::Missing(key.into()))?;
        out["kind"] = json!("request");
        out["scope"] = json!(label(out["project_slug"].as_str()));
        out["reports"] = json!(all(
            &self.db,
            "SELECT id,provider_label,review_state,imported_at FROM reports WHERE request_id=?1 AND project_slug IS (SELECT project_slug FROM requests WHERE id=?1) ORDER BY imported_at,rowid",
            key
        )?);
        if out["ingestion_state"] == "awaiting_report" {
            out["paste_ready_prompt"] = json!(ready(
                out["prompt_text"].as_str().unwrap_or_default(),
                key,
                &scope_tags(&self.db, out["project_slug"].as_str())?
            ))
        }
        remove(&mut out, "project_slug");
        Ok(out)
    }
    pub fn import(
        &mut self,
        project: Option<&str>,
        request: Option<&str>,
        body: &str,
        provider: Option<&str>,
        actor: &str,
    ) -> Result<Value> {
        let marker = markers(body)?;
        let req = request.or(marker.id.as_deref()).map(String::from);
        let mut out = self.ingest(
            project,
            req.as_deref(),
            body.as_bytes(),
            "<stdin>",
            provider,
            true,
            actor,
            "option",
            marker,
            true,
        )?;
        out["duplicate"] = json!(out["status"] == "duplicate");
        if out["duplicate"] == false {
            out["review_state"] = json!("unreviewed")
        }
        Ok(out)
    }
    #[allow(clippy::too_many_arguments)]
    pub fn capture(
        &mut self,
        project: Option<&str>,
        request: Option<&str>,
        body: Option<&str>,
        provider: Option<&str>,
        latest: bool,
        yes: bool,
        actor: &str,
    ) -> Result<Value> {
        self.capture_bytes(
            project,
            request,
            body.map(str::as_bytes),
            if body.is_some() {
                "<stdin>"
            } else {
                "<clipboard>"
            },
            provider,
            latest,
            yes,
            actor,
        )
    }
    #[allow(clippy::too_many_arguments)]
    pub fn capture_at(
        &mut self,
        cwd: &Path,
        project: Option<&str>,
        request: Option<&str>,
        body: Option<&str>,
        provider: Option<&str>,
        latest: bool,
        yes: bool,
        actor: &str,
    ) -> Result<Value> {
        self.capture_bytes_at(
            Some(cwd),
            project,
            request,
            body.map(str::as_bytes),
            if body.is_some() {
                "<stdin>"
            } else {
                "<clipboard>"
            },
            provider,
            latest,
            yes,
            actor,
        )
    }
    #[allow(clippy::too_many_arguments)]
    pub fn capture_bytes(
        &mut self,
        project: Option<&str>,
        request: Option<&str>,
        body: Option<&[u8]>,
        source: &str,
        provider: Option<&str>,
        latest: bool,
        yes: bool,
        actor: &str,
    ) -> Result<Value> {
        self.capture_bytes_at(
            None, project, request, body, source, provider, latest, yes, actor,
        )
    }
    #[allow(clippy::too_many_arguments)]
    fn capture_bytes_at(
        &mut self,
        cwd: Option<&Path>,
        project: Option<&str>,
        request: Option<&str>,
        body: Option<&[u8]>,
        source: &str,
        provider: Option<&str>,
        latest: bool,
        yes: bool,
        actor: &str,
    ) -> Result<Value> {
        if [project.is_some(), request.is_some(), latest]
            .into_iter()
            .filter(|x| *x)
            .count()
            > 1
        {
            return Err(Error::Invalid("give exactly one import target".into()));
        }
        let clipboard;
        let data = if let Some(data) = body {
            data
        } else {
            clipboard = capture::paste(false).ok_or_else(|| {
                Error::Invalid(
                    "no clipboard tool found: give a FILE, or - to read the answer from stdin"
                        .into(),
                )
            })?;
            &clipboard
        };
        if data.len() > MAX {
            return Err(Error::Invalid("input too large".into()));
        }
        let marker = markers(&String::from_utf8_lossy(data))?;
        let mut matched = "option";
        let mut req = request.map(|s| s.trim().to_ascii_lowercase());
        let mut p = project.filter(|s| !s.is_empty()).map(String::from);
        // A caller-supplied repository constrains both explicit and embedded
        // request IDs. Check ownership inside the same transaction as ingest.
        if project.is_none()
            && let Some(path) = cwd
        {
            p = self.project_at(path)?;
        }
        let strict = cwd.is_some() && p.is_some();
        if latest {
            req = Some(
                self.db
                    .query_row(
                        "SELECT id FROM requests ORDER BY created_at DESC,rowid DESC LIMIT 1",
                        [],
                        |r| r.get(0),
                    )
                    .optional()?
                    .ok_or_else(|| Error::Missing("no requests yet: run mima ask first".into()))?,
            );
        } else if project.is_none() && req.is_none() {
            if marker.id.is_some() {
                matched = "marker";
                req = marker.id.clone()
            } else {
                if cwd.is_none() {
                    p = self.project_at(&std::env::current_dir()?)?;
                }
                let mut waiting = self.waiting(p.as_deref())?;
                if waiting.len() == 1 {
                    matched = "only_waiting_request";
                    req = waiting.pop()
                }
            }
        }
        self.ingest(
            p.as_deref(),
            req.as_deref(),
            data,
            source,
            provider,
            yes || matched == "marker",
            actor,
            matched,
            marker,
            strict,
        )
    }
    #[allow(clippy::too_many_arguments)]
    fn ingest(
        &mut self,
        project: Option<&str>,
        request: Option<&str>,
        data: &[u8],
        source: &str,
        provider: Option<&str>,
        yes: bool,
        actor: &str,
        matched: &str,
        marker: capture::Marker,
        strict: bool,
    ) -> Result<Value> {
        if data.len() > MAX || data.trim_ascii().is_empty() {
            return Err(Error::Invalid("empty or oversized import".into()));
        }
        if marker.id.is_some() && marker.id.as_deref() != request {
            return Err(Error::Conflict("conflicting request marker".into()));
        }
        let decoded = String::from_utf8_lossy(data);
        let body = decoded.strip_prefix('\u{feff}').unwrap_or(&decoded);
        let key = id("rep");
        let sha = format!("{:x}", Sha256::digest(data));
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let mut p = project.map(String::from);
        let mut question: Option<String> = None;
        if let Some(req) = request {
            let (slug, q, prompt): (Option<String>, String, String) = tx
                .query_row(
                    "SELECT project_slug,question,prompt_text FROM requests WHERE id=?",
                    [req],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )
                .optional()?
                .ok_or_else(|| Error::Missing(req.into()))?;
            if strict && p != slug {
                return Err(Error::Conflict(
                    "request missing from selected scope".into(),
                ));
            }
            if echo(body, &prompt, &ready(&prompt, req, &[])) {
                return Err(Error::Conflict(format!(
                    "this looks like your prompt for {req}, not an answer to it"
                )));
            }
            p = slug;
            question = Some(q);
        }
        let project = p.as_deref();
        let kind = scope(project)?;
        let mut target = evidence(
            json!({"request_id":request,"scope":label(project),"project_slug":project,"question":question,"file":source,"bytes":data.len(),"sha256":sha,"starts":preview(body),"has_marker":marker.id.is_some(),"looks_cut_off":marker.cut,"matched_by":matched}),
        );
        sanitize(&mut target);
        if !yes {
            return Err(Error::Conflict(format!(
                "import needs confirmation: re-run with --yes ({target})"
            )));
        }
        let mut out = evidence(
            json!({"request_id":request,"scope_type":kind,"project_slug":project,"sha256":sha,"target":target}),
        );
        let existing: Option<String> = tx.query_row(
            "SELECT id FROM reports WHERE request_id IS ? AND project_slug IS ? AND content_sha256=?",
            params![request,project,sha], |r|r.get(0)
        ).optional()?;
        if let Some(existing) = existing {
            out["report_id"] = json!(existing);
            out["status"] = json!("duplicate");
            return Ok(out);
        }
        let filename = if source.starts_with('<') {
            None
        } else {
            Path::new(source).file_name().and_then(|s| s.to_str())
        };
        let date = now(&tx)?;
        if let Some(req) = request {
            let earlier = all(
                &tx,
                "SELECT id FROM reports WHERE request_id=? ORDER BY imported_at,rowid",
                req,
            )?;
            if !earlier.is_empty() {
                out["earlier_reports"] = json!(
                    earlier
                        .into_iter()
                        .map(|r| r["id"].clone())
                        .collect::<Vec<_>>()
                )
            }
            tx.execute(
                "UPDATE requests SET ingestion_state='ingested' WHERE id=?",
                [req],
            )?;
            tx.execute("DELETE FROM search_fts WHERE rowid IN (SELECT rowid FROM search_items WHERE item_key=?)",[req])?;
            tx.execute("DELETE FROM search_items WHERE item_key=?", [req])?;
        }
        tx.execute("INSERT INTO reports(id,request_id,scope_type,project_slug,raw_bytes,content_sha256,source_filename,provider_label,imported_at,imported_by) VALUES(?,?,?,?,?,?,?,?,?,?)",params![key,request,kind,project,data,sha,filename,provider,date,required(actor)?])?;
        index_report(&tx, &key, true)?;
        tx.commit()?;
        out["report_id"] = json!(key);
        out["status"] = json!("imported");
        Ok(out)
    }
    pub fn review(&mut self, report: &str, fields: &Value, actor: &str) -> Result<Value> {
        self.review_with(report, fields, actor, false)
    }
    pub fn review_with(
        &mut self,
        report: &str,
        fields: &Value,
        actor: &str,
        draft: bool,
    ) -> Result<Value> {
        let actor = required(actor)?;
        let mut digest = json!({});
        if draft {
            digest["draft"] = json!(true);
            digest["draft_by"] = json!(actor)
        }
        if !fields["summary"].is_null() {
            let s = fields["summary"]
                .as_str()
                .ok_or_else(|| Error::Invalid("summary must be a string".into()))?
                .trim();
            if s.chars().count() > 300 {
                return Err(Error::Invalid("summary too long".into()));
            }
            if !s.is_empty() {
                digest["summary"] = json!(s);
            }
        }
        for k in ["findings", "uncertainties", "citations", "tags"] {
            let values: Vec<String> = match &fields[k] {
                Value::Null => vec![],
                Value::String(s) => vec![s.clone()],
                v => serde_json::from_value(v.clone())
                    .map_err(|_| Error::Invalid(format!("{k} must contain only strings")))?,
            };
            let mut seen = HashSet::new();
            let values: Vec<_> = values
                .iter()
                .map(|s| s.trim())
                .filter(|s| !s.is_empty() && (k != "citations" || seen.insert(*s)))
                .map(String::from)
                .collect();
            if k == "tags" {
                let tags = clean_tags(values.into_iter());
                if !tags.is_empty() {
                    digest[k] = json!(tags)
                }
            } else {
                digest[k] = json!(values)
            }
        }
        if !draft && digest["findings"] == json!([]) && digest["uncertainties"] == json!([]) {
            return Err(Error::Invalid(
                "review needs a finding or uncertainty".into(),
            ));
        }
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let (previous, imported, old_summary): (String, String, Option<String>) = tx
            .query_row(
                "SELECT review_state,imported_at,json_extract(digest_json,'$.summary') FROM reports WHERE id=?",
                [report],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?
            .ok_or_else(|| Error::Missing(report.into()))?;
        if draft && previous == "reviewed" {
            return Err(Error::Conflict("already_reviewed".into()));
        }
        let state = if draft { "unreviewed" } else { "reviewed" };
        let date = if draft { imported } else { now(&tx)? };
        let reviewer = (!draft).then_some(actor);
        let reviewed = (!draft).then_some(&date);
        let provider = fields["provider"]
            .as_str()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        // Draft summaries affect the embedding even though the full-text body is unchanged.
        if previous != state || (draft && old_summary.as_deref() != digest["summary"].as_str()) {
            invalidate_vector(&tx, report)?;
        }
        tx.execute("UPDATE reports SET review_state=?,reviewed_at=?,reviewed_by=?,digest_json=?,provider_label=coalesce(?,provider_label) WHERE id=?",params![state,reviewed,reviewer,digest.to_string(),provider,report])?;
        index_report(&tx, report, false)?;
        for row in all(
            &tx,
            "SELECT decision_id FROM decision_evidence WHERE report_id=?",
            report,
        )? {
            let k = row["decision_id"].as_str().unwrap_or_default();
            index_decision(&tx, k)?;
        }
        tx.commit()?;
        Ok(
            json!({"report_id":report,"review_state":state,"reviewed_at":reviewed,"reviewed_by":reviewer,"digest":digest,"previously_reviewed":previous=="reviewed"}),
        )
    }
    pub fn read_report(
        &self,
        key: &str,
        offset: usize,
        outline: bool,
        section: Option<&str>,
    ) -> Result<Value> {
        self.report(key, offset, outline, section, false)
    }
    pub fn raw_report(&self, key: &str) -> Result<Value> {
        self.report(key, 0, false, None, true)
    }
    fn report(
        &self,
        key: &str,
        mut offset: usize,
        outline: bool,
        section: Option<&str>,
        raw: bool,
    ) -> Result<Value> {
        if (outline && section.is_some()) || (offset != 0 && (outline || section.is_some())) {
            return Err(Error::Invalid(
                "choose one of outline, offset or section".into(),
            ));
        }
        let (mut out,bytes)=self.db.query_row(
            "SELECT r.id,r.request_id,q.question,r.project_slug,r.source_filename,r.provider_label,
                    r.imported_at,r.imported_by,r.review_state,r.reviewed_at,r.reviewed_by,r.digest_json,
                    r.content_sha256 AS sha256,r.raw_bytes
             FROM reports r LEFT JOIN requests q ON q.id=r.request_id AND q.project_slug IS r.project_slug WHERE r.id=?",
            [key], |r|{
                let mut v=json!({});
                let last=r.as_ref().column_count()-1;
                for i in 0..last {
                    v[r.as_ref().column_name(i)?]=json!(r.get::<_,Option<String>>(i)?)
                }
                Ok((v,r.get::<_,Vec<u8>>(last)?))
            }
        ).optional()?.ok_or_else(||Error::Missing(key.into()))?;
        let decoded = String::from_utf8_lossy(&bytes);
        let text = decoded.trim_start_matches('\u{feff}');
        let chars: Vec<_> = text.chars().collect();
        let headings = sections(text);
        let mut end = chars.len();
        if let Some(name) = section {
            let needle = required(name.trim().trim_start_matches('#'))?.to_lowercase();
            let matches = |exact: bool| {
                headings.iter().position(|(_, _, h)| {
                    let h = h.trim_start_matches('#').trim().to_lowercase();
                    if exact {
                        h == needle
                    } else {
                        h.contains(&needle)
                    }
                })
            };
            let i = matches(true)
                .or_else(|| matches(false))
                .ok_or_else(|| Error::Missing(format!("section {name}")))?;
            let (off, level, h) = &headings[i];
            offset = *off;
            out["section"] = json!(h);
            if let Some(row) = headings[i + 1..].iter().find(|r| r.1 <= *level) {
                end = row.0
            }
        }
        if offset > end {
            return Err(Error::Invalid("offset past end".into()));
        }
        let mut next = None;
        if raw {
            out["raw_base64"] = json!(STANDARD.encode(&bytes))
        } else if outline {
            end = offset
        } else if chars.len() - offset > 10000 {
            let mut page = offset + 10000;
            if let Some(n) = chars[offset + 5000..page].iter().rposition(|c| *c == '\n') {
                page = offset + 5001 + n
            }
            if page < end {
                end = page;
                next = Some(end)
            }
        }
        if outline || offset == 0 && next.is_some() && section.is_none() {
            out["outline"] = make_outline(&chars, &headings)
        }
        out["next_command"] = json!(next.map(|n| format!("mima read {key} --offset {n} --json")));
        out["scope"] = json!(
            out["project_slug"]
                .as_str()
                .map(|p| format!("project:{p}"))
                .unwrap_or("general".into())
        );
        remove(&mut out, "project_slug");
        out["digest"] = serde_json::from_str(out["digest_json"].as_str().unwrap_or("null"))?;
        remove(&mut out, "digest_json");
        let (summary, tags) = metadata(text);
        out["summary"] = out["digest"]
            .get("summary")
            .cloned()
            .unwrap_or(json!(summary));
        out["tags"] = out["digest"].get("tags").cloned().unwrap_or(json!(tags));
        out["bytes"] = json!(bytes.len());
        out["kind"] = json!("report");
        out["offset"] = json!(offset);
        out["next_offset"] = json!(next);
        out["content_chars"] = json!(chars.len());
        out["content"] = json!(chars[offset..end].iter().collect::<String>());
        for field in ["summary", "tags"] {
            out[format!("{field}_source")] = if !out["digest"][field].is_null() {
                json!("review")
            } else if out[field].is_null() || out[field] == json!([]) {
                Value::Null
            } else {
                json!("answer")
            }
        }
        let mut decisions = all(
            &self.db,
            "SELECT d.id,d.project_slug,d.choice,d.rationale,d.status,d.created_at,(SELECT id FROM implementations WHERE decision_id=d.id ORDER BY created_at DESC,rowid DESC LIMIT 1) AS imp FROM decisions d JOIN decision_evidence e ON e.decision_id=d.id WHERE e.report_id=? ORDER BY d.created_at,d.rowid",
            key,
        )?;
        for d in &mut decisions {
            if d["status"] == "active" {
                d["rationale"] = json!(shorten(d["rationale"].as_str().unwrap_or_default(), 160))
            } else {
                remove(d, "rationale");
                d["replaced_by"] =
                    views::replacement(&self.db, d["id"].as_str().unwrap_or_default())?
            }
            d["implemented"] = json!(!d["imp"].is_null());
            d["verification_status"] = if let Some(imp) = d["imp"].as_str() {
                json!(self.db.query_row("SELECT status FROM verifications WHERE implementation_id=? ORDER BY verified_at DESC,rowid DESC LIMIT 1",[imp],|r|r.get::<_,String>(0)).optional()?.unwrap_or_else(||"pending".into()))
            } else {
                json!("not_implemented")
            };
            remove(d, "imp");
        }
        out["cited_by_decisions"] = json!(decisions);
        let related=self.db.prepare(
            "SELECT dst_key AS key,kind,weight FROM graph_edges e
             WHERE src_key=?1 AND kind!='has_section' AND (kind!='similar_to' OR EXISTS (
                 SELECT 1 FROM graph_nodes s JOIN graph_nodes d ON s.embed_model=d.embed_model
                 WHERE s.node_key=e.src_key AND d.node_key=e.dst_key AND length(s.vec)=length(d.vec)))
             UNION ALL SELECT src_key,kind,weight FROM graph_edges
             WHERE dst_key=?1 AND kind NOT IN ('has_section','similar_to')
             ORDER BY weight DESC,key LIMIT 5"
        )?.query_map([key],|r|{
            let weight=(r.get::<_,f64>(2)?*10000.).round()/10000.;
            Ok(json!({"id":r.get::<_,String>(0)?,"kind":r.get::<_,String>(1)?,"weight":weight}))
        })?.collect::<rusqlite::Result<Vec<_>>>()?;
        if !related.is_empty() {
            out["related"] = json!(related)
        }
        let mut result = evidence(out);
        if !raw {
            sanitize(&mut result)
        }
        Ok(result)
    }
}
pub(crate) fn invalidate_vector(tx: &Connection, key: &str) -> Result<()> {
    tx.execute(
        "UPDATE graph_nodes SET vec=NULL,embed_model=NULL WHERE node_key=?",
        [key],
    )?;
    tx.execute(
        "DELETE FROM graph_edges WHERE kind='similar_to' AND (src_key=?1 OR dst_key=?1)",
        [key],
    )?;
    Ok(())
}
fn make_outline(chars: &[char], headings: &[(usize, usize, String)]) -> Value {
    let mut levels: Vec<_> = headings.iter().map(|r| r.1).collect();
    levels.sort_unstable();
    levels.dedup();
    levels.truncate(3);
    loop {
        let mut list = vec![];
        let mut size = 0;
        let mut push = |heading: String, offset: usize| {
            let item = json!({"heading":heading,"offset":offset});
            size += item.to_string().chars().count() + 5;
            if size > 3000 {
                return false;
            }
            list.push(item);
            true
        };
        if levels.is_empty() && chars.iter().any(|c| !c.is_whitespace()) {
            let mut pos = 0;
            let mut part = 1;
            while pos < chars.len() && push(format!("Part {part}"), pos) {
                let end = chars.len().min(pos + 2500);
                pos = if end < chars.len() {
                    chars[pos..end]
                        .iter()
                        .rposition(|c| *c == '\n')
                        .filter(|&n| n > 0)
                        .map_or(end, |n| pos + n + 1)
                } else {
                    end
                };
                part += 1;
            }
        } else {
            for (offset, level, h) in headings {
                if levels.contains(level) && !push(truncate(h, 101 + level), *offset) {
                    break;
                }
            }
        }
        if size <= 3000 || levels.len() <= 1 {
            return json!(list);
        }
        levels.pop();
    }
}
