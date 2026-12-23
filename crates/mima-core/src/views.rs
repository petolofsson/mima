use super::*;
use regex::Regex;
use std::collections::HashSet;
use std::sync::LazyLock;
pub fn sanitize(v: &mut Value) {
    static HIDDEN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\p{Cf}+").unwrap());
    static CONTROL: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]+").unwrap());
    static COMMENT: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?s)<!--.*?(?:-->|\z)").unwrap());
    static IMAGE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?i)!\[[^\]]*\]\(\s*https?://[^)]*\)").unwrap());
    match v {
        Value::Object(o) => o.values_mut().for_each(sanitize),
        Value::Array(a) => a.iter_mut().for_each(sanitize),
        Value::String(s) => {
            let visible =
                HIDDEN.replace_all(s.trim_start_matches('\u{feff}'), "[removed hidden char]");
            let visible = CONTROL.replace_all(&visible, "[removed control char]");
            let visible = COMMENT.replace_all(&visible, "[removed HTML comment]");
            *s = IMAGE
                .replace_all(&visible, "[removed external image]")
                .into_owned()
        }
        _ => {}
    }
}
pub fn replacement(db: &Connection, id: &str) -> Result<Value> {
    let mut key = id.to_owned();
    let mut seen = HashSet::from([key.clone()]);
    let mut result = Value::Null;
    while let Some((next, title)) = db
        .query_row(
            "SELECT id,choice FROM decisions WHERE supersedes_decision_id=?1 AND project_slug=(SELECT project_slug FROM decisions WHERE id=?1)",
            [&key],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?
    {
        if !seen.insert(next.clone()) {
            break;
        }
        result = json!({"id":next,"choice":title});
        key = next;
    }
    Ok(result)
}
pub fn reports(db: &Connection, id: &str) -> Result<Value> {
    let mut ids = vec![];
    let mut drafts = vec![];
    let mut stmt=db.prepare("SELECT r.id,r.review_state FROM reports r JOIN decision_evidence e ON r.id=e.report_id WHERE e.decision_id=? ORDER BY e.id")?;
    let mut rows = stmt.query([id])?;
    while let Some(r) = rows.next()? {
        let key: String = r.get(0)?;
        if r.get::<_, String>(1)? != "reviewed" {
            drafts.push(key.clone())
        }
        ids.push(key)
    }
    let mut v = json!({"reports":ids});
    if !drafts.is_empty() {
        v["unreviewed_reports"] = json!(drafts)
    }
    Ok(v)
}
fn pointers(db: &Connection, h: &Hit) -> Result<Value> {
    let id = &h.id;
    if h.item_type == "request" {
        return Ok(db.query_row(
            "SELECT id AS request_id,ingestion_state FROM requests WHERE id=?",
            [id],
            object,
        )?);
    }
    if !h.item_type.ends_with("_decision") {
        return Ok(db.query_row("SELECT id AS report_id,request_id,provider_label,review_state,reviewed_by FROM reports WHERE id=?",[id],object)?);
    }
    let mut v=db.query_row("SELECT status,supersedes_decision_id AS supersedes,(SELECT id FROM decisions WHERE supersedes_decision_id=d.id) AS superseded_by FROM decisions d WHERE d.id=?",[id],object)?;
    let ev = reports(db, id)?;
    v["evidence_reports"] = ev["reports"].clone();
    if ev["unreviewed_reports"].is_array() {
        v["unreviewed_reports"] = ev["unreviewed_reports"].clone()
    }
    let mut implementations = all(
        db,
        "SELECT m.id,m.repo,m.change_ref,coalesce(v.status,'pending') verification_status,v.proof_json FROM implementations m LEFT JOIN verifications v ON v.id=(SELECT id FROM verifications WHERE implementation_id=m.id ORDER BY verified_at DESC,rowid DESC LIMIT 1) WHERE m.decision_id=? ORDER BY m.created_at,m.rowid",
        id,
    )?;
    for item in &mut implementations {
        if let Some(raw) = item["proof_json"].as_str() {
            let proof: Value = serde_json::from_str(raw)?;
            for k in [
                "command",
                "exit_code",
                "duration_ms",
                "git_head",
                "git_dirty",
            ] {
                if let Some(value) = proof.get(k) {
                    item["proof"][k] = value.clone()
                }
            }
        }
        remove(item, "proof_json");
    }
    v["implementations"] = json!(implementations);
    Ok(v)
}
fn full(db: &Connection, s: &Search, h: &Hit, n: usize) -> Result<Value> {
    let mut out = json!({"id":h.id,"scope":h.scope,"date":h.date,"item_type":h.item_type,"title_or_question":h.title,"snippet":h.snippet,"source_pointers":pointers(db,h)?,"trust":h.trust});
    if !h.tags.is_empty() {
        out["tags"] = json!(h.tags)
    }
    if h.item_type.ends_with("_decision") {
        out["choice"] = json!(h.title);
        if s.compact {
            remove(&mut out, "title_or_question")
        }
        if s.compact && n > 0 && !h.snippet.is_empty() {
            out["read_for_rationale"] = json!(true)
        } else {
            let reason: String =
                db.query_row("SELECT rationale FROM decisions WHERE id=?", [&h.id], |r| {
                    r.get(0)
                })?;
            out["rationale"] = json!(shorten(&reason, 1000));
        }
        if h.item_type == "superseded_decision" {
            out["label"] = json!("superseded");
            out["replaced_by"] = replacement(db, &h.id)?
        }
    } else if h.item_type != "request" {
        let (summary, source) = db.query_row(
            "SELECT json_extract(digest_json,'$.summary'),raw_bytes FROM reports WHERE id=?",
            [&h.id],
            |r| {
                if let Some(s) = r.get::<_, Option<String>>(0)?.filter(|s| !s.is_empty()) {
                    return Ok((Some(s), "review"));
                }
                let bytes = r.get_ref(1)?.as_blob()?;
                Ok((
                    research::metadata(&String::from_utf8_lossy(bytes)).0,
                    "answer",
                ))
            },
        )?;
        if let Some(summary) = summary {
            out["summary"] = json!(summary);
            out["summary_source"] = json!(source);
        }
        if h.tier == 4 {
            out["label"] = json!("outdated");
            out["replaced_by"] = report_replacements(db, &h.id)?
        }
        let terms = retrieval::words(&s.query);
        if !terms.is_empty() {
            let q = terms
                .iter()
                .map(|w| format!("\"{w}\""))
                .collect::<Vec<_>>()
                .join(" OR ");
            let sections=db.prepare("SELECT rs.heading,char_offset FROM sections_fts JOIN report_sections rs ON rs.id=sections_fts.rowid WHERE sections_fts MATCH ? AND report_id=? AND rs.heading<>'' ORDER BY bm25(sections_fts,4.0,1.0),char_offset LIMIT 3")?.query_map([&q,&h.id],|r|Ok(json!({"heading":shorten(&r.get::<_,String>(0)?,100),"offset":r.get::<_,i64>(1)?})))?.collect::<rusqlite::Result<Vec<_>>>()?;
            if !sections.is_empty() {
                out["matching_sections"] = json!(sections)
            }
        }
    }
    if let Some(score) = h.score {
        out["score"] = json!((score * 10000.).round_ties_even() / 10000.);
        out["matched"] = json!(if h.partial { "some words" } else { "all words" })
    } else if let Some(score) = h.vector_score {
        out["vector_score"] = json!((score * 10000.).round_ties_even() / 10000.);
        out["matched"] = json!("semantic")
    }
    Ok(out)
}
impl Mima {
    pub fn search(&self, s: &Search, v: Option<&Vector>) -> Result<Value> {
        let tx = self.db.unchecked_transaction()?;
        let mut hints = retrieval::Hints::default();
        let rows = retrieval::rank(&tx, s, v, &mut hints)?;
        let mut items = vec![];
        let mut history = vec![];
        for (n, h) in rows.iter().enumerate() {
            if !s.choices {
                items.push(full(&tx, s, h, n)?);
                continue;
            }
            if h.item_type == "superseded_decision" {
                history.push(json!({"id":h.id,"replaced_by":replacement(&tx,&h.id)?}));
                continue;
            }
            let mut item = json!({"scope":h.scope,"id":h.id,"choice":h.title});
            if items.len() < 3 && !h.title.contains(h.snippet.trim_matches('…')) {
                item["snippet"] = json!(h.snippet)
            }
            items.push(item)
        }
        let mut out = json!({"query":s.query,"count":items.len(),"items":items});
        crate::leads::attach(&tx, s, &rows, &hints, &mut out)?;
        if s.choices {
            out["scope"] = json!(format!(
                "project:{}",
                s.project.as_deref().unwrap_or_default()
            ))
        }
        if !history.is_empty() {
            out["superseded"] = json!(history)
        }
        if std::env::var("MIMA_DEBUG").as_deref() == Ok("1") {
            for h in rows {
                eprintln!(
                    "{}",
                    json!({"event":"search.candidate","id":h.id,"keyword_rank":h.keyword_rank,"vector_rank":h.vector_rank,"partial":h.partial,"tier":h.tier})
                )
            }
        }
        tx.commit()?;
        let mut answer = evidence(out);
        sanitize(&mut answer);
        Ok(answer)
    }
}

pub(crate) fn report_replacements(db: &Connection, key: &str) -> Result<Value> {
    let mut replacements = vec![];
    for d in all(
        db,
        "SELECT e.decision_id FROM decision_evidence e JOIN reports r ON r.id=e.report_id JOIN decisions d ON d.id=e.decision_id WHERE r.id=? AND d.project_slug=r.project_slug ORDER BY e.id",
        key,
    )? {
        let rep = replacement(db, d["decision_id"].as_str().unwrap_or_default())?;
        if !rep.is_null() && !replacements.contains(&rep) {
            replacements.push(rep)
        }
    }
    Ok(json!(replacements))
}
