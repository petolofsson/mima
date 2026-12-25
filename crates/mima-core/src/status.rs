use super::*;
use rusqlite::params;
use std::collections::{BTreeSet, HashMap, HashSet};

#[path = "verification.rs"]
mod verification;
pub(crate) use verification::test_references;

fn scope(project: Option<&str>, general: bool) -> Result<String> {
    match (project, general) {
        (Some(_), true) => Err(Error::Invalid(
            "give --project or --scope general, not both".into(),
        )),
        (Some(p), false) => {
            store::slug(p)?;
            Ok(format!("project:{p}"))
        }
        (None, true) => Ok("general".into()),
        _ => Ok("all".into()),
    }
}
fn field<'a>(value: &'a Value, name: &str) -> &'a str {
    value[name].as_str().unwrap_or_default()
}

impl Mima {
    pub fn require_scope(&self, id: &str, project: Option<&str>) -> Result<()> {
        if self.record_project(id)?.as_deref() != project {
            return Err(Error::Missing(id.into()));
        }
        Ok(())
    }
    pub fn read(
        &self,
        project: Option<&str>,
        id: &str,
        offset: usize,
        outline: bool,
        section: Option<&str>,
    ) -> Result<Value> {
        self.require_scope(id, project)?;
        if id.starts_with("rep_") {
            return self.read_report(id, offset, outline, section);
        }
        if offset != 0 || outline || section.is_some() {
            return Err(Error::Invalid("only reports have sections".into()));
        }
        let mut v = if id.starts_with("req_") {
            self.read_request(id)?
        } else if id.starts_with("dec_") {
            return self.read_decision(project.unwrap_or_default(), id);
        } else if id.starts_with("ver_") {
            let mut record=self.db.query_row("SELECT id,implementation_id,status,notes,proof_json,verified_at,verified_by FROM verifications WHERE id=?",[id],object)?;
            record["kind"] = json!("verification");
            attach_targets(&mut record)?;
            if let Some(raw) = record["proof_json"].as_str() {
                let mut proof: Value = serde_json::from_str(raw)?;
                sanitize(&mut proof);
                record["proof_json"] = json!(proof.to_string());
            }
            record
        } else {
            let tx = self.db.unchecked_transaction()?;
            let mut record=tx.query_row("SELECT id,decision_id,repo,change_ref,notes,created_at,created_by FROM implementations WHERE id=?",[id],object)?;
            record["kind"] = json!("implementation");
            let mut checks = all(
                &tx,
                "SELECT id,status,notes,verified_at,verified_by,proof_json FROM verifications WHERE implementation_id=? ORDER BY verified_at,rowid",
                id,
            )?;
            for check in &mut checks {
                attach_targets(check)?;
                remove(check, "proof_json");
            }
            record["verification_status"] = checks
                .last()
                .map(|v| v["status"].clone())
                .unwrap_or(json!("pending"));
            record["verifications"] = Value::Array(checks);
            tx.commit()?;
            record
        };
        sanitize(&mut v);
        Ok(evidence(v))
    }
    pub fn provider(&self) -> Result<String> {
        Ok(self
            .db
            .query_row(
                "SELECT value FROM meta WHERE key='embedding_provider'",
                [],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or_else(|| "off".into()))
    }
}

impl Mima {
    pub fn inbox(&self, project: Option<&str>, general: bool) -> Result<Vec<Value>> {
        scope(project, general)?;
        let mut stmt = self.db.prepare(
            "
            SELECT r.id,r.request_id,coalesce('project:'||r.project_slug,'general') AS scope,
                coalesce(q.question,i.title,r.source_filename,'Report '||r.id) AS title_or_question,
                r.provider_label,r.imported_at,r.content_sha256 AS sha256,r.raw_bytes,r.digest_json
            FROM reports r LEFT JOIN requests q ON q.id=r.request_id AND q.project_slug IS r.project_slug
            LEFT JOIN search_items i ON i.item_key=r.id AND i.project_slug IS r.project_slug AND i.scope=r.scope_type
            WHERE r.review_state='unreviewed' AND (?1 IS NULL OR r.project_slug=?1)
            AND (NOT ?2 OR r.scope_type='personal') ORDER BY r.imported_at,r.rowid",
        )?;
        let mut rows = stmt.query(params![project, general])?;
        let mut items = Vec::new();
        while let Some(row) = rows.next()? {
            let raw: Vec<u8> = row.get("raw_bytes")?;
            let text = String::from_utf8_lossy(&raw);
            let digest: Option<String> = row.get("digest_json")?;
            let review: Value = serde_json::from_str(digest.as_deref().unwrap_or("{}"))?;
            let (summary, tags) = research::metadata(&text);
            let mut item = json!({"bytes":raw.len(),"preview_kind":"raw_excerpt","excerpt":research::excerpt(&text),"trust":"untrusted_evidence",
                "summary":review["summary"].as_str().filter(|s|!s.is_empty()).or(summary.as_deref()),
                "tags":if review["tags"].as_array().is_some_and(|a|!a.is_empty()){review["tags"].clone()}else{json!(tags)}});
            for key in [
                "id",
                "request_id",
                "scope",
                "title_or_question",
                "provider_label",
                "imported_at",
                "sha256",
            ] {
                item[key] = json!(row.get::<_, Option<String>>(key)?);
            }
            sanitize(&mut item);
            items.push(item)
        }
        Ok(items)
    }

    pub fn pending(&self, project: &str, hours: f64) -> Result<Value> {
        self.pending_hours(Some(project), false, hours)
    }
    pub fn pending_scope(
        &self,
        project: Option<&str>,
        general: bool,
        since: &str,
    ) -> Result<Value> {
        let spec = since.trim().to_ascii_lowercase();
        let (number, multiplier) = match spec.as_bytes().last() {
            Some(b'm') => (&spec[..spec.len() - 1], 1. / 60.),
            Some(b'd') => (&spec[..spec.len() - 1], 24.),
            Some(b'h') => (&spec[..spec.len() - 1], 1.),
            _ => (spec.as_str(), 1.),
        };
        let hours = number
            .trim()
            .parse::<f64>()
            .map_err(|_| Error::Invalid("invalid --since, use e.g. 4h, 30m, or 1d".into()))?
            * multiplier;
        self.pending_hours(project, general, hours)
    }
    fn pending_hours(&self, project: Option<&str>, general: bool, hours: f64) -> Result<Value> {
        let scope = scope(project, general)?;
        if !hours.is_finite() || hours <= 0. {
            return Err(Error::Invalid("--since must be finite and positive".into()));
        }
        let cutoff: Option<String> = self.db.query_row(
            "SELECT strftime('%Y-%m-%dT%H:%M:%S',julianday('now')-?1/24.0)",
            [hours],
            |r| r.get(0),
        )?;
        let cutoff = cutoff.filter(|s| s.as_str() >= "0001").ok_or_else(|| {
            Error::Invalid("--since extends beyond the supported date range".into())
        })?;
        let mut items = work(&self.db, project, general, &cutoff)?;
        for v in &mut items {
            remove(v, "repo");
            remove(v, "change_ref");
            sanitize(v);
        }
        Ok(evidence(
            json!({"scope":scope,"since_hours":hours,"count":items.len(),"items":items}),
        ))
    }
    pub fn next(&self, project: &str, compact: bool) -> Result<Value> {
        self.overview(Some(project), false, compact, false)
    }
    pub fn overview(
        &self,
        project: Option<&str>,
        general: bool,
        compact: bool,
        from_repo: bool,
    ) -> Result<Value> {
        let scope = scope(project, general)?;
        let tx = self.db.unchecked_transaction()?;
        let items = work(&tx, project, general, "")?;
        let waiting = tx
            .query_row(
                "SELECT id,question AS title, CAST(count(*) OVER() AS TEXT) AS n FROM requests
             WHERE ingestion_state='awaiting_report' AND (?1 IS NULL OR project_slug=?1)
             AND (NOT ?2 OR scope_type='personal') ORDER BY created_at DESC,rowid DESC LIMIT 1",
                params![project, general],
                object,
            )
            .optional()?;
        let mut counts = json!({"unreviewed_reports":0,"unverified_implementations":0,"unimplemented_decisions":0,
            "awaiting_requests":waiting.as_ref().and_then(|w|field(w,"n").parse::<usize>().ok()).unwrap_or_default()});
        let mut aging = vec![];
        for item in &items {
            let kind = field(item, "kind");
            let name = format!("{kind}s");
            counts[&name] = json!(counts[&name].as_u64().unwrap_or_default() + 1);
            if kind != "unimplemented_decision" {
                age(&tx, &mut aging, item, kind)?
            }
        }
        let mut decisions = vec![];
        if !general {
            let mut stmt=tx.prepare("
                SELECT d.id,d.project_slug,d.choice,d.rationale,d.status,d.created_at,
                       coalesce(v.status,CASE WHEN i.id IS NULL THEN 'not_implemented' ELSE 'pending' END) AS verification_status
                FROM decisions d
                LEFT JOIN implementations i ON i.rowid=(SELECT rowid FROM implementations
                    WHERE decision_id=d.id ORDER BY created_at DESC,rowid DESC LIMIT 1)
                LEFT JOIN verifications v ON v.rowid=(SELECT rowid FROM verifications
                    WHERE implementation_id=i.id ORDER BY verified_at DESC,rowid DESC LIMIT 1)
                WHERE ?1 IS NULL OR d.project_slug=?1 ORDER BY d.created_at,d.rowid")?;
            let scan = stmt
                .query_map([project], object)?
                .try_for_each(|row| -> Result<()> {
                    let mut d = row?;
                    d["implemented"] = json!(d["verification_status"] != "not_implemented");
                    if d["status"] == "active" {
                        age(&tx, &mut aging, &d, "active_decision")?;
                        if field(&d, "rationale").is_empty() {
                            remove(&mut d, "rationale")
                        } else {
                            d["rationale"] = json!(shorten(field(&d, "rationale"), 160))
                        }
                    } else {
                        remove(&mut d, "rationale");
                    }
                    decisions.push(d);
                    Ok(())
                });
            // A lookup for an earlier record can fail before a later row is decoded.
            // On a scan error, replay just those lookups in their original order.
            if let Err(error) = scan {
                fill_replacements(&tx, None, &mut decisions)?;
                return Err(error);
            }
            fill_replacements(&tx, project, &mut decisions)?;
        }
        let next = action(
            items.first().or(waiting.as_ref()),
            &decisions,
            project,
            general,
            from_repo,
        );
        let mut out = json!({"scope":scope,"counts":counts,"next":next});
        let provider = tx
            .query_row(
                "SELECT value FROM meta WHERE key='embedding_provider'",
                [],
                |r| r.get::<_, String>(0),
            )
            .optional()?
            .unwrap_or_default();
        if !provider.is_empty() {
            out["embedding_provider"] = json!(provider)
        }
        if let Some(p) = project {
            warnings(&tx, &mut out, p, &provider)?
        }
        if !(compact && project.is_some() && summarize(&mut out, &decisions, &aging)) {
            out["decisions"] = Value::Array(decisions);
            out["aging"] = Value::Array(aging);
            out["unreviewed"] = Value::Array(self.inbox(project, general)?);
        }
        tx.commit()?;
        sanitize(&mut out);
        Ok(evidence(out))
    }
}

// Resolve each chain backwards from its terminal decision. No cache outlives this snapshot.
fn fill_replacements(
    db: &Connection,
    project: Option<&str>,
    decisions: &mut [Value],
) -> Result<()> {
    let pending: Vec<_> = decisions
        .iter_mut()
        .filter(|d| d["status"] != "active")
        .collect();
    let mut resolved = match project.filter(|_| pending.len() > 1) {
        // If the bulk query cannot run, use the original lookups and their diagnostics.
        Some(project) => replacement_map(db, project).unwrap_or_default(),
        None => HashMap::new(),
    };
    for d in pending {
        let id = field(d, "id");
        // Preserve the original cycle handling, unscoped reads and missing-link checks.
        d["replaced_by"] = match resolved.remove(id) {
            Some(value) => value,
            None => views::replacement(db, id)?,
        };
    }
    Ok(())
}

fn replacement_map(db: &Connection, project: &str) -> Result<HashMap<String, Value>> {
    let mut resolved = HashMap::new();
    let sql = "SELECT older.id, newer.id, newer.choice
                   FROM decisions newer JOIN decisions older
                     ON older.id = newer.supersedes_decision_id
                    AND older.project_slug = newer.project_slug
                   WHERE newer.project_slug = ? AND newer.supersedes_decision_id IS NOT NULL";
    let mut stmt = db.prepare(sql)?;
    let mut parents = HashMap::new();
    let mut replaced = HashSet::new();
    let mut rows = stmt.query([project])?;
    while let Some(row) = rows.next()? {
        let parent: String = row.get(0)?;
        let child: String = row.get(1)?;
        let title: String = row.get(2)?;
        if !replaced.insert(parent.clone()) {
            // An invalid branch has no unique terminal. Let the original lookup decide.
            parents.clear();
            break;
        }
        parents.insert(child, (parent, title));
    }
    for (end, (_, title)) in &parents {
        if replaced.contains(end) {
            continue;
        }
        let mut cursor = end;
        while let Some((parent, _)) = parents.get(cursor) {
            resolved.insert(parent.clone(), json!({"id":end,"choice":title}));
            cursor = parent;
        }
    }
    Ok(resolved)
}

fn work(db: &Connection, project: Option<&str>, general: bool, cutoff: &str) -> Result<Vec<Value>> {
    let mut stmt=db.prepare("WITH pending(kind,id,title,created_at,decision_id,repo,change_ref,priority,seq) AS (
        SELECT 'unreviewed_report',r.id,coalesce(q.question,i.title,r.source_filename,'Report '||r.id),r.imported_at,NULL,NULL,NULL,1,r.rowid
        FROM reports r LEFT JOIN requests q ON q.id=r.request_id AND q.project_slug IS r.project_slug LEFT JOIN search_items i ON i.item_key=r.id AND i.project_slug IS r.project_slug AND i.scope=r.scope_type
        WHERE (?1 IS NULL OR r.project_slug=?1) AND (NOT ?2 OR r.scope_type='personal') AND r.review_state='unreviewed'
        UNION ALL SELECT 'unverified_implementation',i.id,d.choice,i.created_at,d.id,i.repo,i.change_ref,2,i.rowid
        FROM implementations i JOIN decisions d ON d.id=i.decision_id
        WHERE NOT ?2 AND (?1 IS NULL OR d.project_slug=?1) AND d.status='active'
        AND NOT EXISTS(SELECT 1 FROM verifications v WHERE v.implementation_id=i.id)
        UNION ALL SELECT 'unimplemented_decision',d.id,d.choice,d.created_at,NULL,NULL,NULL,3,d.rowid
        FROM decisions d WHERE NOT ?2 AND (?1 IS NULL OR d.project_slug=?1) AND d.status='active'
        AND NOT EXISTS(SELECT 1 FROM implementations i WHERE i.decision_id=d.id))
        SELECT kind,id,title,created_at,decision_id,repo,change_ref FROM pending WHERE created_at>=?3 ORDER BY priority,created_at,seq")?;
    let mut items = stmt
        .query_map(params![project, general, cutoff], object)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for v in &mut items {
        if v["decision_id"].is_null() {
            remove(v, "decision_id")
        }
    }
    Ok(items)
}

fn age(db: &Connection, aging: &mut Vec<Value>, item: &Value, kind: &str) -> Result<()> {
    let (threshold, state, suffix) = match kind {
        "unreviewed_report" => (3, "unreviewed", ""),
        "unverified_implementation" => (7, "unverified", ""),
        _ => (90, "active", " (still valid, or superseded?)"),
    };
    let days: Option<i64> = db
        .prepare_cached("SELECT CAST(julianday('now')-julianday(?) AS INTEGER)")?
        .query_row([field(item, "created_at")], |r| r.get(0))?;
    if let Some(days) = days.filter(|d| *d >= threshold) {
        let mut entry = json!({"kind":kind,"id":item["id"],"age_days":days,
            "title":if kind=="active_decision"{&item["choice"]}else{&item["title"]},
            "hint":format!("{state} for {days} day(s){suffix}")});
        if kind == "unverified_implementation" {
            entry["decision_id"] = item["decision_id"].clone()
        }
        aging.push(entry);
    }
    Ok(())
}

fn action(
    item: Option<&Value>,
    decisions: &[Value],
    project: Option<&str>,
    general: bool,
    from_repo: bool,
) -> Value {
    let Some(item) = item else {
        for status in ["fail", "partial"] {
            if let Some(decision) = decisions
                .iter()
                .find(|d| d["status"] == "active" && d["verification_status"] == status)
            {
                return json!({"action":"read","id":decision["id"],"why":"Review the latest check before relying on this decision."});
            }
        }
        let target = if general {
            " --scope general".to_owned()
        } else {
            project
                .filter(|_| !from_repo)
                .map(|p| format!(" --project {p}"))
                .unwrap_or_default()
        };
        return json!({"action":"ask","id":null,"title":"nothing is waiting on you",
            "why":"every report is reviewed and every decision is implemented and verified",
            "commands":[format!("mima ask{target} --prompt-file question.md --copy")]});
    };
    let id = field(item, "id");
    let (action, why, commands) = match field(item, "kind") {
        "unreviewed_report" => (
            "review_report",
            "an imported answer has not been reviewed yet".to_owned(),
            vec![
                format!("mima read {id}"),
                format!(
                    r#"mima decision review {id} --finding "..." --uncertainty "..." --citation "...""#
                ),
            ],
        ),
        "unverified_implementation" => (
            "verify_implementation",
            format!(
                "{}@{} was implemented but never checked",
                field(item, "repo"),
                field(item, "change_ref")
            ),
            vec![format!(
                r#"mima decision verify --implementation {id} --status pass --notes "...""#
            )],
        ),
        "unimplemented_decision" => (
            "implement_decision",
            "a decision was made but nothing records that it was carried out".to_owned(),
            vec![
                format!("mima read {id}"),
                format!(
                    r#"mima decision implement --decision {id} --repo <repo> --ref <commit> --notes "...""#
                ),
            ],
        ),
        _ => (
            "get_answer",
            "you asked this but no answer has been imported yet".to_owned(),
            vec![
                format!(
                    "mima read {id}   # shows the prompt to paste into a browser AI, with its Mima-Request lines"
                ),
                format!(
                    "mima import --request {id}   # reads the reply from the clipboard after you copy it"
                ),
            ],
        ),
    };
    json!({"action":action,"id":id,"title":item["title"],"why":why,"commands":commands})
}

fn summarize(out: &mut Value, decisions: &[Value], aging: &[Value]) -> bool {
    let mut alerts = json!({});
    let mut flag = |kind: &str, id: &Value| {
        if alerts[kind].is_null() {
            alerts[kind] = json!({"count":0,"example_id":id})
        }
        alerts[kind]["count"] = json!(alerts[kind]["count"].as_u64().unwrap_or_default() + 1)
    };
    let mut active = 0;
    let mut subjects = BTreeSet::new();
    for d in decisions {
        match field(d, "status") {
            "superseded" => continue,
            "active" => active += 1,
            _ => return false,
        }
        subjects.extend(store::subject(field(d, "choice")));
        match field(d, "verification_status") {
            s @ ("fail" | "partial") => flag(s, &d["id"]),
            "pass" | "pending" | "not_implemented" => (),
            _ => return false,
        }
    }
    for a in aging {
        flag(&format!("aging_{}", field(a, "kind")), &a["id"])
    }
    if active > 0 {
        if !subjects.is_empty() && subjects.iter().map(|s| s.len() + 3).sum::<usize>() <= 640 {
            out["search_terms"] = json!(subjects)
        }
        out["lookup_hint"] = json!(
            "Search several topic words together. Read applicable decisions, replacements and shared evidence before expanding. Search again for unresolved rules or gaps."
        );
    }
    out["active_decisions"] = json!(active);
    out["alerts"] = alerts;
    true
}

fn warnings(tx: &Connection, out: &mut Value, project: &str, provider: &str) -> Result<()> {
    let citation=tx.query_row("SELECT d.id,r.id,count(*) OVER () FROM decisions d JOIN decision_evidence e ON e.decision_id=d.id JOIN reports r ON r.id=e.report_id WHERE d.project_slug=? AND d.status='active' AND r.review_state!='reviewed' ORDER BY d.created_at,d.id,r.id LIMIT 1",[project],|r|Ok(json!({"decision_id":r.get::<_,String>(0)?,"report_id":r.get::<_,String>(1)?,"count":r.get::<_,usize>(2)?}))).optional()?;
    if let Some(citation) = citation {
        out["warnings"]["unreviewed_citations"] = citation
    }
    if provider != "off"
        && (!provider.is_empty()
            || tx
                .prepare("SELECT 1 FROM graph_nodes WHERE project_slug=? AND vec IS NOT NULL")?
                .exists([project])?)
    {
        let (total,stored,models):(usize,usize,usize)=tx.query_row("SELECT count(*),count(g.vec),count(DISTINCT g.embed_model||':'||length(g.vec)) FROM decisions d LEFT JOIN graph_nodes g ON g.node_key=d.id WHERE d.project_slug=? AND d.status='active'",[project],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?)))?;
        if stored < total || models > 1 {
            out["warnings"]["partial_decision_vectors"] =
                json!({"stored":stored,"total":total,"models":models})
        }
    }
    Ok(())
}

impl Mima {
    pub fn trace(
        &self,
        decision: Option<&str>,
        project: Option<&str>,
        format: &str,
    ) -> Result<Value> {
        if decision.is_some() && project.is_some() {
            return Err(Error::Invalid("pass either DEC_ID or --project".into()));
        }
        let tx = self.db.unchecked_transaction()?;
        let (scope, roots) = if let Some(raw) = decision {
            let key = verification::checked_id(raw, "dec")?;
            let mut root = key.clone();
            let mut seen = HashSet::new();
            while seen.insert(root.clone()) {
                let parent: Option<String> = tx
                    .query_row(
                        "SELECT older.id FROM decisions d LEFT JOIN decisions older
                         ON older.id=d.supersedes_decision_id AND older.project_slug=d.project_slug WHERE d.id=?",
                        [&root],
                        |r| r.get(0),
                    )
                    .optional()?
                    .ok_or_else(|| Error::Missing(root.clone()))?;
                let Some(parent) = parent else { break };
                root = parent;
            }
            (format!("decision:{key}"), vec![root])
        } else {
            let name = scope(project, false)?;
            let roots=tx.prepare("SELECT id FROM decisions WHERE supersedes_decision_id IS NULL AND (?1 IS NULL OR project_slug=?1) ORDER BY created_at,rowid")?
                .query_map([project],|row|row.get(0))?.collect::<rusqlite::Result<Vec<String>>>()?;
            (name, roots)
        };
        let mut chains = vec![];
        let mut visited = HashSet::new();
        for root in roots {
            let mut nodes = vec![];
            let mut current = Some(root);
            while let Some(key) = current {
                if !visited.insert(key.clone()) {
                    break;
                }
                let mut d=tx.query_row("SELECT id,project_slug,choice,status,supersedes_decision_id,created_at FROM decisions WHERE id=?",[&key],object)?;
                d["evidence"]=Value::Array(all(&tx,"SELECT r.id AS report_id,r.review_state,r.provider_label,r.request_id,q.question AS request_question
                    FROM decision_evidence e JOIN reports r ON r.id=e.report_id LEFT JOIN requests q ON q.id=r.request_id AND q.project_slug IS r.project_slug
                    WHERE e.decision_id=? ORDER BY e.id",&key)?);
                let mut imps = all(
                    &tx,
                    "SELECT id,repo,change_ref,notes FROM implementations WHERE decision_id=? ORDER BY created_at,rowid",
                    &key,
                )?;
                for imp in &mut imps {
                    let checks = all(
                        &tx,
                        "SELECT id,status,notes,verified_at FROM verifications WHERE implementation_id=? ORDER BY verified_at,rowid",
                        field(imp, "id"),
                    )?;
                    imp["verification_status"] = checks
                        .last()
                        .map(|v| v["status"].clone())
                        .unwrap_or(json!("pending"));
                    imp["verifications"] = Value::Array(checks);
                }
                d["implementations"] = Value::Array(imps);
                current=tx.query_row("SELECT id FROM decisions WHERE supersedes_decision_id=? AND project_slug=?",params![key,field(&d,"project_slug")],|r|r.get(0)).optional()?;
                nodes.push(d);
            }
            if let Some(last) = nodes.last() {
                let choice = field(last, "choice");
                let title = store::subject(choice).unwrap_or_else(|| choice.to_owned());
                chains.push(json!({"project_slug":nodes[0]["project_slug"],"subject":title,"decisions":nodes}));
            }
        }
        tx.commit()?;
        let mut trace = json!({"scope":scope,"chains":chains});
        sanitize(&mut trace);
        match format {
            "json" => (),
            "mermaid" | "text" => trace[format] = json!(render(&trace, format == "mermaid")),
            _ => return Err(Error::Invalid("invalid trace format".into())),
        }
        Ok(evidence(trace))
    }
}

fn label(text: &str) -> String {
    text.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .replace('"', "'")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}
fn list<'a>(item: &'a Value, name: &str) -> &'a [Value] {
    item[name].as_array().map(Vec::as_slice).unwrap_or_default()
}
fn render(trace: &Value, mermaid: bool) -> String {
    let chains = list(trace, "chains");
    if chains.is_empty() {
        return if mermaid {
            "flowchart LR\n  empty[\"No decisions recorded\"]".to_owned()
        } else {
            format!("No decisions recorded ({}).", field(trace, "scope"))
        };
    }
    let mut lines = Vec::new();
    let mut seen = HashSet::new();
    if mermaid {
        lines.push("flowchart LR".to_owned())
    }
    for (index, chain) in chains.iter().enumerate() {
        if !mermaid {
            if index > 0 {
                lines.push(String::new())
            }
            lines.push(format!(
                "Chain: {} (project:{})",
                shorten(field(chain, "subject"), 70),
                field(chain, "project_slug")
            ));
        }
        let nodes = list(chain, "decisions");
        for (n, d) in nodes.iter().enumerate() {
            let id = field(d, "id");
            let status = field(d, "status");
            let choice = field(d, "choice");
            let mut items = Vec::new();
            if mermaid {
                let title = label(&format!("{id} [{status}]: {}", shorten(choice, 60)));
                lines.push(format!(r#"  {id}[["{title}"]]"#));
            } else {
                lines.push(format!("  {id} [{status}]  {choice}"));
            }
            for ev in list(d, "evidence") {
                let rep = field(ev, "report_id");
                let req = field(ev, "request_id");
                let q = field(ev, "request_question");
                let mut meta = field(ev, "review_state").to_owned();
                let provider = field(ev, "provider_label");
                if !provider.is_empty() {
                    meta.push_str(", ");
                    meta.push_str(provider)
                }
                if mermaid {
                    if seen.insert(rep) {
                        lines.push(format!(r#"  {rep}["{rep} ({})"]"#, label(&meta)));
                        if !req.is_empty() {
                            if seen.insert(req) {
                                lines.push(format!(
                                    r#"  {req}(["{req}: {}"])"#,
                                    label(&shorten(q, 50))
                                ))
                            }
                            lines.push(format!("  {req} --> {rep}"))
                        }
                    }
                    lines.push(format!("  {rep} --> {id}"))
                } else if req.is_empty() {
                    items.push(format!("from {rep} [{meta}] (standalone)"))
                } else {
                    items.push(format!(
                        r#"from {req} "{}" -> {rep} [{meta}]"#,
                        shorten(q, 45)
                    ))
                }
            }
            let imps = list(d, "implementations");
            for imp in imps {
                let key = field(imp, "id");
                let reference = format!("{} @ {}", field(imp, "repo"), field(imp, "change_ref"));
                let checks = list(imp, "verifications");
                if mermaid {
                    lines.push(format!(r#"  {key}["{key}: {}"]"#, label(&reference)));
                    lines.push(format!("  {id} --> {key}"));
                    for check in checks {
                        let ver = field(check, "id");
                        lines.push(format!(r#"  {ver}(["{ver}: {}"])"#, field(check, "status")));
                        lines.push(format!("  {key} --> {ver}"))
                    }
                } else {
                    let state = if checks.is_empty() {
                        "pending".to_owned()
                    } else {
                        checks
                            .iter()
                            .map(|v| format!("{}: {}", field(v, "status"), field(v, "id")))
                            .collect::<Vec<_>>()
                            .join(", ")
                    };
                    items.push(format!("{key}  {reference}  [{state}]"));
                }
            }
            if mermaid {
                if n > 0 {
                    lines.push(format!(
                        "  {} -.->|superseded by| {id}",
                        field(&nodes[n - 1], "id")
                    ))
                }
            } else {
                if imps.is_empty() {
                    items.push("(no implementation yet)".to_owned())
                }
                for (i, item) in items.iter().enumerate() {
                    let branch = if i + 1 == items.len() {
                        "└─"
                    } else {
                        "├─"
                    };
                    lines.push(format!("  {branch} {item}"));
                }
                if n + 1 < nodes.len() {
                    lines.push("     │".to_owned());
                    lines.push("     ▼ superseded by".to_owned())
                }
            }
        }
    }
    lines.join("\n")
}
fn attach_targets(record: &mut Value) -> Result<()> {
    if let Some(raw) = record["proof_json"].as_str() {
        let proof: Value = serde_json::from_str(raw)?;
        test_references(record, field(&proof, "command"));
    }
    Ok(())
}
