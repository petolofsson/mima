use super::*;
#[derive(Default)]
pub struct Engine {
    #[cfg(feature = "local")]
    local: Option<local::Local>,
}
impl Engine {
    fn encode(&mut self, provider: &str, text: &str) -> Result<Vector> {
        if disabled() {
            return Err(Error::Conflict("embeddings disabled".into()));
        }
        if std::env::var("MIMA_EMBED_PROVIDER")
            .is_ok_and(|p| !p.trim().is_empty() && p.trim().to_ascii_lowercase() != provider)
        {
            return Err(Error::Conflict("embedding provider conflict".into()));
        }
        if provider != "local" {
            return hosted::encode(provider, text);
        }
        if std::env::var("MIMA_EMBED_MODEL").is_ok_and(|m| m != "BAAI/bge-small-en-v1.5") {
            return Err(Error::Invalid(
                "installed local model is BAAI/bge-small-en-v1.5".into(),
            ));
        }
        #[cfg(feature = "local")]
        {
            if self.local.is_none() {
                let path = |k: &str| {
                    std::env::var_os(k)
                        .map(std::path::PathBuf::from)
                        .ok_or_else(|| Error::Invalid(format!("missing {k}")))
                };
                self.local = Some(local::Local::load(
                    &path("ORT_DYLIB_PATH")?,
                    &path("MIMA_RS_MODEL")?,
                )?);
            }
            self.local.as_mut().unwrap().encode(text)
        }
        #[cfg(not(feature = "local"))]
        {
            let _ = text;
            Err(Error::Invalid("local feature disabled".into()))
        }
    }
    pub fn search(&mut self, db: &Mima, s: &Search) -> Result<Value> {
        let start = std::time::Instant::now();
        let result = self.search_inner(db, s);
        if std::env::var("MIMA_DEBUG").as_deref() == Ok("1") {
            use std::io::Write;
            let response = result.as_ref().ok();
            let count = |key: &str| response.and_then(|v| v[key].as_array()).map_or(0, Vec::len);
            let _ = writeln!(
                std::io::stderr(),
                "{}",
                json!({"event":"search.evidence","success":result.is_ok(),"items":count("items"),"decisions":count("decision_matches"),"sources":count("source_matches"),"elapsed_ms":start.elapsed().as_millis()})
            );
        }
        result
    }
    fn search_inner(&mut self, db: &Mima, s: &Search) -> Result<Value> {
        let provider = db.provider()?;
        if provider == "off" || s.query.trim().is_empty() {
            return db.search(s, None);
        }
        let local = self.encode(&provider, &s.query);
        let mut v = db.search(s, local.as_ref().ok())?;
        if let Err(ref e) = local {
            v["warnings"] = json!([format!("keyword only: {e}")])
        } else if let Ok(ref vector) = local {
            let mut query = db.db.prepare(
                "SELECT 1 FROM graph_nodes
                WHERE (vec IS NULL OR length(vec)!=?3 OR embed_model IS NOT ?4)
                AND (?1 IS NULL OR project_slug=?1) AND (?2 IS NOT 'general' OR scope='personal')",
            )?;
            if query.exists(rusqlite::params![
                s.project,
                s.scope,
                vector.values.len() * 4,
                vector.model
            ])? {
                v["warnings"] = json!(["Incomplete embedding coverage. Run reindex."])
            }
        }
        Ok(v)
    }
    pub fn reindex(&mut self, db: &mut Mima, provider: &str) -> Result<Value> {
        self.rebuild(db, Some(provider), true, None)
    }
    pub fn refresh(&mut self, db: &mut Mima) -> Result<Value> {
        self.rebuild(db, None, false, None)
    }
    pub fn refresh_decision(&mut self, db: &mut Mima, id: &str) -> Result<Value> {
        self.rebuild(db, None, false, Some(id))
    }
    pub fn refresh_report(&mut self, db: &mut Mima, id: &str) -> Result<Value> {
        self.rebuild(db, None, false, Some(id))
    }
    pub fn maintain(&mut self, db: &mut Mima, provider: Option<&str>, all: bool) -> Result<Value> {
        if provider.is_some_and(|p| p != "off") && !all {
            return Err(Error::Invalid("provider change requires --all".into()));
        }
        self.rebuild(db, provider, all, None)
    }
    pub fn decide(
        &mut self,
        db: &mut Mima,
        project: &str,
        d: &Decision,
        actor: &str,
    ) -> Result<Value> {
        let provider = db.provider()?;
        let vector = if d.supersedes.is_none() && provider != "off" && !disabled() {
            Some(self.encode(&provider, d.choice.trim())?)
        } else {
            None
        };
        db.decide_checked(project, d, actor, vector.as_ref())
    }
    fn rebuild(
        &mut self,
        db: &mut Mima,
        requested: Option<&str>,
        all: bool,
        only: Option<&str>,
    ) -> Result<Value> {
        let tx = db
            .db
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let current = tx
            .query_row(
                "SELECT value FROM meta WHERE key='embedding_provider'",
                [],
                |r| r.get::<_, String>(0),
            )
            .optional()?
            .unwrap_or_else(|| "off".into());
        let provider = requested.unwrap_or(&current);
        let mut count = 0;
        let mut reports = std::collections::HashSet::new();
        let mut decisions = 0;
        match provider {
            "off" => {}
            "local" | "ollama" | "compatible" | "openai" | "gemini" => {
                let mut shape = if requested.is_some() {
                    let v = self.encode(provider, "Mima provider check")?;
                    Some((v.model, v.values.len()))
                } else {
                    None
                };
                let mut stmt=tx.prepare("
                    SELECT g.node_key, CASE
                        WHEN d.id IS NOT NULL THEN d.choice||char(10)||d.rationale||char(10)||f.tags
                        WHEN s.id IS NOT NULL THEN s.heading||char(10)||s.body
                        WHEN i.item_type='finding' THEN i.title||char(10)||f.body
                        ELSE i.title END,
                        CASE WHEN i.item_type='unreviewed_report' THEN f.body END,
                        CASE WHEN i.item_type='unreviewed_report' THEN json_extract(r.digest_json,'$.summary') END
                    FROM graph_nodes g
                    LEFT JOIN search_items i ON i.item_key=g.node_key
                    LEFT JOIN search_fts f ON f.rowid=i.rowid
                    LEFT JOIN decisions d ON d.id=g.node_key
                    LEFT JOIN reports r ON r.id=g.node_key
                    LEFT JOIN report_sections s ON g.node_key='sec:'||s.report_id||':'||s.char_offset
                    WHERE (?1 OR g.vec IS NULL) AND (?2 IS NULL OR g.node_key=?2
                        OR instr(g.node_key,'sec:'||?2||':')=1
                        OR g.node_key IN (SELECT decision_id FROM decision_evidence WHERE report_id=?2))")?;
                let mut rows = stmt.query(rusqlite::params![all, only])?;
                let mut vectors = vec![];
                while let Some(row) = rows.next()? {
                    let key: String = row.get(0)?;
                    let mut text: String = row.get(1)?;
                    if let Some(raw) = row.get::<_, Option<String>>(2)?
                        && let Some(summary) = row
                            .get::<_, Option<String>>(3)?
                            .filter(|s| !s.is_empty())
                            .or_else(|| research::metadata(&raw).0)
                    {
                        text.push('\n');
                        text.push_str(&summary)
                    }
                    let v = self.encode(
                        provider,
                        if key.starts_with("sec:") {
                            &text
                        } else {
                            text.trim()
                        },
                    )?;
                    if key.starts_with("dec_") {
                        decisions += 1
                    } else {
                        reports.insert(key.split(':').nth(1).unwrap_or(&key).to_owned());
                    }
                    let expected = shape.get_or_insert_with(|| (v.model.clone(), v.values.len()));
                    if *expected != (v.model.clone(), v.values.len()) {
                        return Err(Error::Conflict("inconsistent embedding shape".into()));
                    }
                    let bytes: Vec<u8> = v.values.into_iter().flat_map(f32::to_le_bytes).collect();
                    vectors.push((key, v.model, bytes));
                }
                drop(rows);
                drop(stmt);

                count = vectors.len();
                let mut changed = std::collections::HashSet::new();
                for (key, model, bytes) in vectors {
                    changed.insert(key.clone());
                    tx.execute(
                        "UPDATE graph_nodes SET vec=?,embed_model=? WHERE node_key=?",
                        rusqlite::params![bytes, model, key],
                    )?;
                }
                if let Some((model, dim)) = shape {
                    if requested.is_some() && tx.prepare("SELECT 1 FROM graph_nodes WHERE vec IS NULL OR embed_model IS NOT ? OR length(vec)!=?")?.exists(rusqlite::params![model,dim*4])?{
                        return Err(Error::Conflict("incomplete vectors, provider change rolled back".into()))
                    }
                    rebuild_edges(&tx, (!all).then_some(&changed), &model, dim)?;
                }
            }
            _ => {
                return Err(Error::Invalid("unknown embedding provider".into()));
            }
        }
        if requested.is_some() {
            tx.execute(
                "INSERT OR REPLACE INTO meta VALUES('embedding_provider',?)",
                [provider],
            )?;
        }
        let mut result = json!({"embedding_provider":provider,"vectors":count});
        if only.is_none() {
            result["reports_reindexed"] = json!(reports.len());
            result["decisions_reindexed"] = json!(decisions);
            result["vector_nodes"] =
                json!(tx.query_row("SELECT count(vec) FROM graph_nodes", [], |r| {
                    r.get::<_, i64>(0)
                })?);
            result["similar_edges"] = json!(tx.query_row(
                "SELECT count(*) FROM graph_edges WHERE kind='similar_to'",
                [],
                |r| r.get::<_, i64>(0)
            )?);
            let mut stmt = tx.prepare(
                "SELECT node_type,count(*) FROM graph_nodes WHERE vec IS NULL GROUP BY node_type",
            )?;
            for row in stmt.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))? {
                let (kind, n) = row?;
                result["missing_vectors"][kind] = json!(n);
            }
        }
        tx.commit()?;
        Ok(result)
    }
}
fn rebuild_edges(
    tx: &Connection,
    only: Option<&std::collections::HashSet<String>>,
    model: &str,
    dim: usize,
) -> Result<()> {
    let mut stmt=tx.prepare("SELECT node_key,node_type,project_slug,weight,vec FROM graph_nodes WHERE embed_model=? AND length(vec)=?")?;
    let nodes = stmt
        .query_map(rusqlite::params![model, dim * 4], |r| {
            let bytes: Vec<u8> = r.get(4)?;
            let mut v: Vec<f64> = bytes
                .as_chunks::<4>()
                .0
                .iter()
                .map(|b| f32::from_le_bytes(*b) as f64)
                .collect();
            let norm = v.iter().map(|x| x * x).sum::<f64>().sqrt();
            if norm > 0. {
                for x in &mut v {
                    *x /= norm
                }
            }
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, f64>(3)?,
                v,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    if let Some(keys) = only {
        for k in keys {
            tx.execute(
                "DELETE FROM graph_edges WHERE kind='similar_to' AND src_key=?",
                [k],
            )?;
        }
    } else {
        tx.execute("DELETE FROM graph_edges WHERE kind='similar_to'", [])?;
    }
    let mut insert = tx.prepare(
        "INSERT INTO graph_edges(src_key,dst_key,kind,weight) VALUES(?,?,'similar_to',?)",
    )?;
    for (src, kind, project, _, a) in &nodes {
        if kind == "section" || only.is_some_and(|keys| !keys.contains(src)) {
            continue;
        }
        let mut hits = vec![];
        for (dst, _, p, w, b) in &nodes {
            if src == dst || (p.is_some() && p != project) {
                continue;
            }
            let score = a.iter().zip(b).map(|(x, y)| x * y).sum::<f64>();
            if score >= 0.72 {
                hits.push(((score * w * 10000.).round_ties_even() / 10000., dst))
            }
        }
        hits.sort_by(|a, b| b.0.total_cmp(&a.0).then(b.1.cmp(a.1)));
        for (w, dst) in hits.into_iter().take(5) {
            insert.execute(rusqlite::params![src, dst, w])?;
        }
    }
    Ok(())
}

fn disabled() -> bool {
    std::env::var("MIMA_NO_EMBED").is_ok_and(|v| v == "1")
}
