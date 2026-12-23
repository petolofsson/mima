use super::*;
#[derive(Default)]
pub struct Engine {
    #[cfg(feature = "local")]
    local: Option<local::Local>,
}
impl Engine {
    fn encode(&mut self, provider: &str, text: &str) -> Result<Vector> {
        self.encode_batch(provider, &[text])?
            .pop()
            .ok_or_else(|| Error::Conflict("missing embedding".into()))
    }
    fn encode_batch(&mut self, provider: &str, texts: &[&str]) -> Result<Vec<Vector>> {
        if disabled() {
            return Err(Error::Conflict("embeddings disabled".into()));
        }
        if std::env::var("MIMA_EMBED_PROVIDER")
            .is_ok_and(|p| !p.trim().is_empty() && p.trim().to_ascii_lowercase() != provider)
        {
            return Err(Error::Conflict("embedding provider conflict".into()));
        }
        if provider != "local" {
            return hosted::encode(provider, texts);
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
            let local = self.local.as_mut().unwrap();
            texts.iter().map(|text| local.encode(text)).collect()
        }
        #[cfg(not(feature = "local"))]
        {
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
        if provider == "off"
            || retrieval::words(&s.query).is_empty()
            || !retrieval::has_vectors(&db.db, s)?
        {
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
        let mut warning = None;
        let vector = if d.supersedes.is_none() && provider != "off" && !disabled()
            && db.db.prepare("SELECT 1 FROM graph_nodes WHERE project_slug=? AND node_type='active_decision' AND vec IS NOT NULL")?.exists([project])? {
            match self.encode(&provider, d.choice.trim()) {
                Ok(v) => Some(v),
                Err(_) => {
                    warning = Some("Only keyword checks were available for possible replacements.");
                    None
                }
            }
        } else {
            None
        };
        let mut out = db.decide_checked(project, d, actor, vector.as_ref())?;
        if let Some(message) = warning {
            out["warnings"] = json!([message]);
        }
        Ok(out)
    }
    fn rebuild(
        &mut self,
        db: &mut Mima,
        requested: Option<&str>,
        all: bool,
        only: Option<&str>,
    ) -> Result<Value> {
        Self::rebuild_with(db, requested, all, only, |provider, texts| {
            self.encode_batch(provider, texts)
        })
    }
    fn rebuild_with(
        db: &mut Mima,
        requested: Option<&str>,
        all: bool,
        only: Option<&str>,
        mut encode: impl FnMut(&str, &[&str]) -> Result<Vec<Vector>>,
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
        if only.is_none() && (all || requested.is_none()) {
            research::repair_indexes(&tx, all)?;
        }
        let mut warning = None;
        let mut count = 0;
        let mut reports = std::collections::HashSet::new();
        let mut decisions = 0;
        match provider {
            "off" => {}
            "local" | "ollama" | "compatible" | "openai" | "gemini" => {
                let mut shape = if requested.is_some() {
                    let v = encode(provider, &["Mima provider check"])?
                        .pop()
                        .ok_or_else(|| {
                            Error::Conflict("missing provider check embedding".into())
                        })?;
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
                        CASE WHEN i.item_type='unreviewed_report' THEN json_extract(r.digest_json,'$.summary') END,
                        CASE WHEN d.id IS NOT NULL THEN 'dec:'||d.project_slug
                              ELSE COALESCE(s.report_id,g.node_key) END AS batch_key
                    FROM graph_nodes g
                    LEFT JOIN search_items i ON i.item_key=g.node_key
                    LEFT JOIN search_fts f ON f.rowid=i.rowid
                    LEFT JOIN decisions d ON d.id=g.node_key
                    LEFT JOIN reports r ON r.id=g.node_key
                    LEFT JOIN report_sections s ON g.node_key='sec:'||s.report_id||':'||s.char_offset
                    WHERE (?1 OR g.vec IS NULL) AND (?2 IS NULL OR g.node_key=?2
                        OR instr(g.node_key,'sec:'||?2||':')=1
                        OR g.node_key IN (SELECT decision_id FROM decision_evidence WHERE report_id=?2))
                    ORDER BY batch_key, s.char_offset, g.node_key")?;
                let mut rows = stmt.query(rusqlite::params![all, only])?;
                let mut vectors = vec![];
                // Keep reports with their own sections and decisions within their project.
                let limit = if provider == "local" {
                    1
                } else {
                    hosted::BATCH_SIZE
                };
                let mut batch: Vec<(String, String)> = Vec::new();
                let mut group = None;
                loop {
                    let row = rows.next()?;
                    let next_group = row.map(|r| r.get::<_, String>(4)).transpose()?;
                    if !batch.is_empty() && (batch.len() == limit || group != next_group) {
                        let texts: Vec<_> = batch.iter().map(|(_, text)| text.as_str()).collect();
                        let result = match encode(provider, &texts) {
                            Ok(result) => result,
                            Err(e) if requested.is_none() && only.is_none() => {
                                // Keep repaired search entries. Do not mix a partial set of
                                // new vectors with the previous model after an outage.
                                vectors.clear();
                                shape = None;
                                warning = Some(format!(
                                    "Vector refresh failed. Retry library reindex. {e}"
                                ));
                                break;
                            }
                            Err(e) => return Err(e),
                        };
                        if result.len() != batch.len() {
                            return Err(Error::Conflict("incomplete embedding batch".into()));
                        }
                        for ((key, _), v) in batch.drain(..).zip(result) {
                            let expected =
                                shape.get_or_insert_with(|| (v.model.clone(), v.values.len()));
                            if *expected != (v.model.clone(), v.values.len()) {
                                return Err(Error::Conflict("inconsistent embedding shape".into()));
                            }
                            let bytes: Vec<u8> =
                                v.values.into_iter().flat_map(f32::to_le_bytes).collect();
                            vectors.push((key, v.model, bytes));
                        }
                    }
                    let Some(row) = row else { break };
                    group = next_group;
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
                    let text = if key.starts_with("sec:") {
                        text.as_str()
                    } else {
                        text.trim()
                    };
                    let text = if provider == "local" {
                        text
                    } else {
                        hosted::clip(text)
                    };
                    if key.starts_with("dec_") {
                        decisions += 1
                    } else {
                        reports.insert(key.split(':').nth(1).unwrap_or(&key).to_owned());
                    }
                    batch.push((key, text.to_owned()));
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
        if let Some(message) = warning {
            result["warnings"] = json!([message]);
        }
        if only.is_none() {
            let (report_count, decision_count) = if all {
                tx.query_row(
                    "SELECT (SELECT count(*) FROM reports),(SELECT count(*) FROM decisions)",
                    [],
                    |r| Ok((r.get::<_, usize>(0)?, r.get::<_, usize>(1)?)),
                )?
            } else {
                (reports.len(), decisions)
            };
            result["reports_reindexed"] = json!(report_count);
            result["decisions_reindexed"] = json!(decision_count);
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

#[cfg(test)]
mod tests {
    use super::*;
    fn library() -> Mima {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(include_str!("schema.sql")).unwrap();
        db.execute_batch("INSERT INTO meta VALUES('embedding_provider','off')")
            .unwrap();
        Mima { db }
    }
    fn vector(value: f32) -> Vector {
        Vector {
            model: "test".into(),
            values: vec![value, 1.],
        }
    }

    fn decision(choice: &str) -> Decision {
        Decision {
            choice: choice.into(),
            rationale: "Protect the archive".into(),
            reports: vec![],
            rules_out: None,
            supersedes: None,
        }
    }

    #[test]
    fn search_and_earlier_research_use_the_current_summary() {
        let mut db = library();
        let topic = "Which queue should jobs use?";
        let req = db.ask(Some("demo"), topic, "test").unwrap();
        let report = db
            .import(
                Some("demo"),
                req["request_id"].as_str(),
                "# Queues\nCelery runs jobs\nMima-Summary: Use Huey.",
                None,
                "test",
            )
            .unwrap();
        for (summary, source) in [("Use Huey.", "answer"), ("Use Celery.", "review")] {
            if source == "review" {
                db.review(
                    report["report_id"].as_str().unwrap(),
                    &json!({"summary":summary,"findings":["Use Celery"]}),
                    "test",
                )
                .unwrap();
            }
            let search = Search {
                query: "celery".into(),
                project: Some("demo".into()),
                ..Default::default()
            };
            let result = db.search(&search, None).unwrap();
            assert_eq!(result["items"][0]["summary"], summary);
            assert_eq!(result["items"][0]["summary_source"], source);
            let next = db.ask(Some("demo"), topic, "test").unwrap();
            assert!(
                next["researched_before"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|r| r["id"] == report["report_id"] && r["summary"] == summary)
            );
        }
    }

    #[test]
    fn repair_uses_source_text_and_keeps_unchanged_offline_vectors() {
        let mut db = library();
        let id = db
            .import(
                Some("demo"),
                None,
                "# Proof\nUnique source\n# Notes\nOther text",
                None,
                "test",
            )
            .unwrap();
        let id = id["report_id"].as_str().unwrap();
        db.review(
            id,
            &json!({"findings":["Reviewed conclusion"],"tags":["audit"]}),
            "test",
        )
        .unwrap();
        let mut d = decision("Storage: keep snapshots");
        d.reports.push(id.into());
        db.decide("demo", &d, "test").unwrap();
        Engine::rebuild_with(&mut db, Some("compatible"), true, None, |_, texts| {
            Ok(vec![vector(1.); texts.len()])
        })
        .unwrap();
        db.db
            .execute_batch(
                "DELETE FROM graph_nodes WHERE node_type='section' AND node_key LIKE '%:0';
            DELETE FROM graph_edges WHERE kind IN ('cites','has_section');
            UPDATE search_fts SET body='stale';
            DELETE FROM sections_fts;
            DELETE FROM report_sections WHERE char_offset=0;",
            )
            .unwrap();
        let fail = |_: &str, _: &[&str]| Err(Error::Conflict("offline".into()));
        assert!(Engine::rebuild_with(&mut db, Some("gemini"), true, None, fail).is_err());
        let count =
            |db: &Mima, sql: &str| db.db.query_row(sql, [], |r| r.get::<_, usize>(0)).unwrap();
        assert_eq!(
            count(&db, "SELECT count(*) FROM search_fts WHERE body='stale'"),
            2
        );
        let result = Engine::rebuild_with(&mut db, None, true, None, fail).unwrap();
        assert!(result["warnings"].is_array());
        assert_eq!(
            count(&db, "SELECT count(*) FROM search_fts WHERE body='stale'"),
            0
        );
        assert_eq!(
            count(
                &db,
                "SELECT count(*) FROM search_fts WHERE body='Reviewed conclusion'"
            ),
            1
        );
        assert_eq!(
            count(
                &db,
                "SELECT count(*) FROM search_fts WHERE body='Protect the archive' AND tags LIKE '%audit%'"
            ),
            1
        );
        assert_eq!(
            count(
                &db,
                "SELECT count(*) FROM sections_fts WHERE sections_fts MATCH 'Unique'"
            ),
            1
        );
        assert_eq!(
            count(
                &db,
                "SELECT count(*) FROM graph_edges WHERE kind IN ('has_section','cites')"
            ),
            3
        );
        assert_eq!(
            count(
                &db,
                "SELECT count(vec) FROM graph_nodes WHERE node_type='section'"
            ),
            1
        );
        db.db.execute_batch("DELETE FROM graph_nodes WHERE node_type='section' AND vec IS NULL; DELETE FROM graph_nodes WHERE node_type='active_decision'").unwrap();
        let fixed = Engine::rebuild_with(&mut db, None, false, None, |_, texts| {
            Ok(vec![vector(2.); texts.len()])
        })
        .unwrap();
        assert_eq!(fixed["vector_nodes"], 4);
        assert_eq!(fixed["vectors"], 3);
        assert_eq!(
            count(
                &db,
                "SELECT count(*) FROM graph_nodes WHERE vec=x'0000803f0000803f'"
            ),
            1
        );
    }

    #[test]
    fn unreachable_provider_keeps_lexical_checks_and_skips_empty_queries() {
        let mut db = library();
        let mut engine = Engine::default();
        // An unknown saved provider fails locally regardless of credentials.
        db.db
            .execute(
                "UPDATE meta SET value='unavailable' WHERE key='embedding_provider'",
                [],
            )
            .unwrap();
        engine
            .decide(
                &mut db,
                "demo",
                &decision("Analytics: prefer SQLite"),
                "test",
            )
            .unwrap();
        db.db
            .execute(
                "UPDATE graph_nodes SET vec=x'0000803f',embed_model='test'",
                [],
            )
            .unwrap();
        let saved = engine
            .decide(
                &mut db,
                "demo",
                &decision("Archive: keep snapshots"),
                "test",
            )
            .unwrap();
        assert!(saved["decision_id"].is_string());
        assert!(matches!(
            engine.decide(
                &mut db,
                "demo",
                &decision("Analytics: prefer Postgres"),
                "test"
            ),
            Err(Error::PossibleReplacement { .. })
        ));
        let mut s = Search {
            query: "analytics".into(),
            project: Some("other".into()),
            ..Default::default()
        };
        assert!(engine.search(&db, &s).unwrap().get("warnings").is_none());
        s.project = Some("demo".into());
        s.tags.push("absent".into());
        assert!(engine.search(&db, &s).unwrap().get("warnings").is_none());
        s.tags.clear();
        let results = engine.search(&db, &s).unwrap();
        assert!(results["warnings"].is_array());
        assert_eq!(results["items"][0]["choice"], "Analytics: prefer SQLite");
    }

    #[test]
    fn report_batches_are_bounded_ordered_and_scoped() {
        let mut db = library();
        let body: String = (0..hosted::BATCH_SIZE + 1)
            .map(|i| format!("# Topic {i}\nbody {i}\n"))
            .collect();
        let id = db.import(Some("a"), None, &body, None, "test").unwrap()["report_id"]
            .as_str()
            .unwrap()
            .to_owned();
        db.import(Some("b"), None, "# Other\nother body", None, "test")
            .unwrap();
        db.db
            .execute(
                "UPDATE meta SET value='gemini' WHERE key='embedding_provider'",
                [],
            )
            .unwrap();
        let mut sizes = vec![];
        let mut position = 0;
        let result = Engine::rebuild_with(&mut db, None, false, Some(&id), |_, texts| {
            sizes.push(texts.len());
            Ok(texts
                .iter()
                .map(|text| {
                    if position > 0 {
                        assert!(text.starts_with(&format!("# Topic {}\n", position - 1)));
                    }
                    position += 1;
                    vector(position as f32)
                })
                .collect())
        })
        .unwrap();
        assert_eq!(sizes, [hosted::BATCH_SIZE, 2]);
        assert_eq!(result["vectors"], hosted::BATCH_SIZE + 2);
        let mut stmt=db.db.prepare("SELECT g.vec FROM graph_nodes g JOIN report_sections s ON g.node_key='sec:'||s.report_id||':'||s.char_offset WHERE s.report_id=? ORDER BY s.char_offset").unwrap();
        let bytes = stmt.query_map([&id], |r| r.get::<_, Vec<u8>>(0)).unwrap();
        for (i, b) in bytes.enumerate() {
            assert_eq!(b.unwrap()[..4], ((i + 2) as f32).to_le_bytes());
        }
        assert_eq!(
            db.db
                .query_row(
                    "SELECT count(vec) FROM graph_nodes WHERE project_slug='b'",
                    [],
                    |r| r.get::<_, usize>(0)
                )
                .unwrap(),
            0
        );
    }

    #[test]
    fn reindex_groups_decisions_by_project_and_rolls_back_bad_batches() {
        let mut db = library();
        for project in ["a", "b"] {
            for suffix in ["first", "second"] {
                db.decide(
                    project,
                    &Decision {
                        choice: format!("{project} {suffix}"),
                        rationale: "test".into(),
                        reports: vec![],
                        rules_out: None,
                        supersedes: None,
                    },
                    "test",
                )
                .unwrap();
            }
        }
        let mut calls = vec![];
        Engine::rebuild_with(&mut db, Some("gemini"), true, None, |_, texts| {
            calls.push(
                texts
                    .iter()
                    .map(|t| t.chars().next().unwrap())
                    .collect::<String>(),
            );
            Ok(vec![vector(1.); texts.len()])
        })
        .unwrap();
        assert_eq!(calls, ["M", "aa", "bb"]);
        for wrong in [
            vec![vector(2.)],
            vec![
                vector(2.),
                Vector {
                    model: "test".into(),
                    values: vec![1.],
                },
            ],
        ] {
            let result = Engine::rebuild_with(&mut db, Some("openai"), true, None, |_, texts| {
                if texts[0].starts_with('b') {
                    return Ok(wrong.clone());
                }
                Ok(vec![vector(2.); texts.len()])
            });
            assert!(result.is_err());
            assert_eq!(db.provider().unwrap(), "gemini");
            let original: Vec<u8> = vector(1.)
                .values
                .into_iter()
                .flat_map(f32::to_le_bytes)
                .collect();
            assert_eq!(
                db.db
                    .query_row(
                        "SELECT count(*) FROM graph_nodes WHERE vec=?",
                        [original],
                        |r| r.get::<_, usize>(0)
                    )
                    .unwrap(),
                4
            );
        }
    }
}
