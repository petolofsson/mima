use super::*;
use crate::retrieval::{tag, words};
use rusqlite::{TransactionBehavior, params};
use serde::Deserialize;
use std::collections::HashSet;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Decision {
    pub choice: String,
    pub rationale: String,
    pub rules_out: Option<String>,
    pub supersedes: Option<String>,
    #[serde(default)]
    pub reports: Vec<String>,
}
pub(crate) fn required(s: &str) -> Result<&str> {
    if s.trim().is_empty() {
        Err(Error::Invalid("expected non-empty text".into()))
    } else {
        Ok(s.trim())
    }
}
pub(crate) fn slug(s: &str) -> Result<()> {
    if s.len() > 64
        || s.starts_with(['_', '-'])
        || s.is_empty()
        || !s
            .bytes()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || b"_-".contains(&c))
    {
        return Err(Error::Invalid("invalid project slug".into()));
    }
    Ok(())
}
pub(crate) fn id(prefix: &str) -> String {
    format!("{prefix}_{}", uuid::Uuid::new_v4())
}
pub(crate) fn now(db: &Connection) -> Result<String> {
    Ok(
        db.query_row("SELECT strftime('%Y-%m-%dT%H:%M:%f000Z','now')", [], |r| {
            r.get(0)
        })?,
    )
}
pub(crate) fn subject(s: &str) -> Option<String> {
    let (a, b) = s.trim().split_once(':')?;
    let a = a.trim();
    if a.is_empty()
        || a.contains(['\n', '`'])
        || a.chars().count() > 60
        || a.split_whitespace().count() > 6
        || !b.starts_with(char::is_whitespace)
        || b.trim().is_empty()
    {
        return None;
    }
    Some(
        a.split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .to_lowercase(),
    )
}
fn stems(s: &str) -> HashSet<String> {
    words(s)
        .into_iter()
        .map(|w| w.chars().take(5).collect::<String>())
        .filter(|w| !w.chars().all(|c| c == '_' || c.is_numeric()))
        .collect()
}
fn ensure_distinct(
    db: &Connection,
    project: &str,
    title: &str,
    vector: Option<&Vector>,
) -> Result<()> {
    let topic = subject(title);
    let terms = stems(title);
    let mut stmt =
        db.prepare("SELECT d.choice,d.id,g.vec,g.embed_model,d.created_at FROM decisions d LEFT JOIN graph_nodes g ON g.node_key=d.id WHERE d.project_slug=? AND d.status='active'")?;
    let mut rows = stmt.query([project])?;
    let mut hits = vec![];
    while let Some(row) = rows.next()? {
        let other: String = row.get(0)?;
        let similar = if let Some(v) = vector
            && row.get::<_, Option<String>>(3)?.as_ref() == Some(&v.model)
            && let Some(bytes) = row.get::<_, Option<Vec<u8>>>(2)?
            && bytes.len() == 4 * v.values.len()
        {
            let (mut dot, mut a, mut b) = (0., 0., 0.);
            for (x, y) in v.values.iter().zip(bytes.as_chunks::<4>().0) {
                let x = f64::from(*x);
                let y = f64::from(f32::from_le_bytes(*y));
                dot += x * y;
                a += x * x;
                b += y * y;
            }
            dot / (a * b).sqrt()
        } else {
            0.
        };
        let old = stems(&other);
        let common = old.intersection(&terms).count();
        let shorter = old.len().min(terms.len()).max(1);
        let same_subject = topic.is_some() && subject(&other) == topic;
        if same_subject || similar >= 0.85 || common >= 2 && 2 * common >= shorter {
            let rank = if same_subject {
                2.
            } else {
                similar.max(common as f64 / shorter as f64)
            };
            hits.push((
                rank,
                row.get::<_, String>(4)?,
                row.get::<_, String>(1)?,
                other,
                same_subject,
            ));
        }
    }
    hits.sort_by(|a, b| b.0.total_cmp(&a.0).then(a.1.cmp(&b.1)).then(a.2.cmp(&b.2)));
    if let Some(first) = hits.first() {
        return Err(Error::PossibleReplacement{
            first:first.2.clone(),
            candidates:hits.into_iter().take(5).map(|(_,created_at,id,choice,same_subject)|
                json!({"id":id,"choice":choice,"same_subject":same_subject,"created_at":created_at})
            ).collect()
        });
    }
    Ok(())
}
pub(crate) struct Entry<'a> {
    pub key: &'a str,
    pub kind: &'a str,
    pub project: Option<&'a str>,
    pub date: &'a str,
    pub title: &'a str,
    pub body: &'a str,
    pub tags: &'a [String],
    pub trust: &'a str,
}
impl Entry<'_> {
    pub fn index(&self, db: &Connection) -> Result<()> {
        let scope = if self.project.is_some() {
            "project"
        } else {
            "personal"
        };
        // Preserve offline vectors only when their indexed inputs still match.
        if self.kind != "request"
            && db
                .prepare(
                    "SELECT 1 FROM graph_nodes g LEFT JOIN search_items i ON i.item_key=g.node_key
             LEFT JOIN search_fts f ON f.rowid=i.rowid WHERE g.node_key=? AND g.vec IS NOT NULL
             AND (i.title IS NOT ? OR (i.item_type='finding' AND f.body IS NOT ?)
                OR (i.item_type IN ('active_decision','superseded_decision') AND f.tags IS NOT ?))",
                )?
                .exists(params![
                    self.key,
                    self.title,
                    self.body,
                    self.tags.join(" ")
                ])?
        {
            research::invalidate_vector(db, self.key)?;
        }
        let row:i64=db.query_row("INSERT INTO search_items(item_key,item_type,scope,project_slug,date,title,tags_json,trust) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(item_key) DO UPDATE SET scope=excluded.scope,project_slug=excluded.project_slug,item_type=excluded.item_type,date=excluded.date,title=excluded.title,tags_json=excluded.tags_json,trust=excluded.trust RETURNING rowid",params![self.key,self.kind,scope,self.project,self.date,self.title,serde_json::to_string(self.tags)?,self.trust],|r|r.get(0))?;
        db.execute("DELETE FROM search_fts WHERE rowid=?", [row])?;
        db.execute(
            "INSERT INTO search_fts(rowid,title,body,tags,concepts) VALUES(?,?,?,?,'')",
            params![row, self.title, self.body, self.tags.join(" ")],
        )?;
        let weight = match self.kind {
            "active_decision" => 1.2,
            "superseded_decision" => 0.35,
            "finding" => 1.,
            "unreviewed_report" => 0.85,
            _ => return Ok(()),
        };
        db.execute("INSERT INTO graph_nodes(node_key,node_type,scope,project_slug,weight,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(node_key) DO UPDATE SET scope=excluded.scope,project_slug=excluded.project_slug,node_type=excluded.node_type,weight=excluded.weight,updated_at=excluded.updated_at",params![self.key,self.kind,scope,self.project,weight,self.date])?;
        Ok(())
    }
}
pub(crate) fn index_decision(db: &Connection, key: &str) -> Result<()> {
    let d = db.query_row("SELECT * FROM decisions WHERE id=?", [key], object)?;
    let get = |k: &str| d[k].as_str().unwrap_or_default();
    let mut tags = subject(get("choice"))
        .map(|s| tag(&s))
        .filter(|s| !s.is_empty())
        .into_iter()
        .collect::<Vec<_>>();
    let mut body = get("rationale").to_owned();
    if let Some(rule) = d["rules_out"].as_str() {
        body.push_str(&format!("\nRules out: {rule}"))
    }
    let mut seen = HashSet::new();
    let mut stmt=db.prepare("SELECT q.question,i.tags_json FROM decision_evidence e JOIN reports r ON r.id=e.report_id LEFT JOIN requests q ON q.id=r.request_id LEFT JOIN search_items i ON i.item_key=r.id WHERE e.decision_id=? ORDER BY r.imported_at")?;
    for item in stmt.query_map([key], |r| {
        Ok((
            r.get::<_, Option<String>>(0)?,
            r.get::<_, Option<String>>(1)?,
        ))
    })? {
        let (q, values) = item?;
        if let Some(q) = q
            && seen.insert(q.clone())
        {
            body.push('\n');
            body.push_str(&q)
        }
        for t in serde_json::from_str::<Vec<String>>(values.as_deref().unwrap_or("[]"))? {
            if !tags.contains(&t) {
                tags.push(t)
            }
        }
    }
    let kind = if get("status") == "active" {
        "active_decision"
    } else {
        "superseded_decision"
    };
    Entry {
        key,
        kind,
        project: Some(get("project_slug")),
        date: get("created_at"),
        title: get("choice"),
        body: &body,
        tags: &tags,
        trust: "owner_record",
    }
    .index(db)
}
impl Mima {
    pub fn link(&mut self, root: &Path, project: &str) -> Result<()> {
        slug(project)?;
        let root = root.canonicalize()?;
        if !root.join(".git").exists() {
            return Err(Error::Invalid("expected Git root".into()));
        }
        self.db.execute(
            "INSERT INTO repo_links(repo_root,project_slug,created_at) VALUES(?,?,?)",
            params![
                root.to_str()
                    .ok_or_else(|| Error::Invalid("project root must be UTF-8".into()))?,
                project,
                now(&self.db)?
            ],
        )?;
        Ok(())
    }
    pub fn decide(&mut self, project: &str, d: &Decision, actor: &str) -> Result<Value> {
        self.decide_checked(project, d, actor, None)
    }
    pub(crate) fn decide_checked(
        &mut self,
        project: &str,
        d: &Decision,
        actor: &str,
        vector: Option<&Vector>,
    ) -> Result<Value> {
        slug(project)?;
        let choice = required(&d.choice)?;
        let rationale = required(&d.rationale)?;
        let rules_out = d
            .rules_out
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let actor = required(actor)?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let key = id("dec");
        let created = now(&tx)?;
        let replaces = d
            .supersedes
            .as_deref()
            .filter(|v| !v.eq_ignore_ascii_case("none"));
        if d.supersedes.is_none() {
            ensure_distinct(&tx, project, choice, vector)?
        }
        if let Some(old) = replaces {
            if tx.execute("UPDATE decisions SET status='superseded' WHERE id=? AND project_slug=? AND status='active'",[old,project])?!=1{return Err(Error::Conflict("replacement requires an active decision in this project".into()))}
            index_decision(&tx, old)?;
            tx.execute(
                "DELETE FROM graph_edges WHERE kind='similar_to' AND dst_key=?",
                [old],
            )?;
            tx.execute(
                "INSERT INTO graph_edges(src_key,dst_key,kind) VALUES(?,?,'supersedes')",
                [&key, old],
            )?;
        }
        tx.execute("INSERT INTO decisions(id,project_slug,choice,rationale,rules_out,supersedes_decision_id,created_at,created_by) VALUES(?,?,?,?,?,?,?,?)",params![key,project,choice,rationale,rules_out,replaces,created,actor])?;
        let mut seen = HashSet::new();
        for report in &d.reports {
            if !seen.insert(report) {
                continue;
            }
            if tx.execute("INSERT INTO decision_evidence(decision_id,report_id) SELECT ?,id FROM reports WHERE id=? AND (project_slug=? OR scope_type='personal')",[&key,report,project])?!=1{return Err(Error::Conflict("missing or out-of-project report".into()))}
            tx.execute(
                "INSERT INTO graph_edges(src_key,dst_key,kind) VALUES(?,?,'cites')",
                [&key, report],
            )?;
        }
        index_decision(&tx, &key)?;
        let evidence = views::reports(&tx, &key)?;
        tx.commit()?;
        let mut result = json!({"decision_id":key,"project_slug":project,"choice":choice,"rationale":rationale,"status":"active","supersedes_decision_id":replaces,"created_at":created,"created_by":actor,"evidence":evidence});
        if let Some(rule) = rules_out {
            result["rules_out"] = json!(rule)
        }
        Ok(result)
    }
    pub fn implement(
        &mut self,
        decision: &str,
        repo: &str,
        change: &str,
        notes: Option<&str>,
        actor: &str,
    ) -> Result<Value> {
        self.implement_with_command(decision, repo, change, notes, actor, None)
    }
    pub fn verify(
        &mut self,
        implementation: &str,
        status: &str,
        notes: Option<&str>,
        actor: &str,
    ) -> Result<Value> {
        self.verify_with_proof(implementation, status, notes, actor, None)
    }
}
