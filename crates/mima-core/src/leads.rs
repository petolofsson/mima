//! Evidence pointers are separate from the ranked page and use its SQLite snapshot.
use super::*;
use retrieval::{TIER, filter, words};
use rusqlite::params_from_iter;
use std::collections::HashSet;
pub fn attach(
    db: &Connection,
    s: &Search,
    rows: &[Hit],
    hints: &retrieval::Hints,
    out: &mut Value,
) -> Result<()> {
    let terms = words(&s.query);
    if terms.is_empty() {
        return Ok(());
    }
    let cap = s.limit.min(3);
    let mut seen: HashSet<_> = rows.iter().map(|h| h.id.clone()).collect();
    if !s.choices && (s.types.is_empty() || s.types.iter().any(|t| t == "finding")) {
        let (cond, args) = filter(&Search {
            types: vec!["finding".into()],
            ..s.clone()
        })?;
        let marker = uuid::Uuid::new_v4().to_string();
        let quoted: Vec<_> = terms.iter().map(|t| format!("\"{t}\"")).collect();
        let mut bind = vec![marker.clone(), marker.clone(), quoted.join(" AND ")];
        bind.extend_from_slice(&args);
        let proximity = if terms.len() > 1 {
            bind.push(format!("NEAR({}, 24)", quoted.join(" ")));
            "sections_fts.rowid NOT IN (SELECT rowid FROM sections_fts WHERE sections_fts MATCH ?),"
        } else {
            ""
        };
        let mut stmt=db.prepare(&format!("SELECT i.item_key, i.project_slug, rs.heading, rs.char_offset, instr(highlight(sections_fts,1,?,''),?)-1, {TIER} AS tier FROM sections_fts JOIN report_sections rs ON rs.id=sections_fts.rowid JOIN search_items i ON i.item_key=rs.report_id WHERE sections_fts MATCH ? AND {cond} ORDER BY tier,{proximity} bm25(sections_fts,4.0,1.0),i.item_key,rs.char_offset"))?;
        let mut rows = stmt.query(params_from_iter(bind))?;
        let mut sources = vec![];
        while let Some(r) = rows.next()? {
            let id: String = r.get(0)?;
            if !seen.insert(id.clone()) {
                continue;
            }
            let scope = r
                .get::<_, Option<String>>(1)?
                .map(|p| format!("project:{p}"))
                .unwrap_or("general".into());
            let start = r.get::<_, usize>(3)?;
            let raw: Vec<u8> =
                db.query_row("SELECT raw_bytes FROM reports WHERE id=?", [&id], |r| {
                    r.get(0)
                })?;
            let skipped = String::from_utf8_lossy(&raw)
                .trim_start_matches('\u{feff}')
                .chars()
                .skip(start)
                .take_while(|c| c.is_whitespace())
                .count();
            let off = start + (r.get::<_, i64>(4)? + skipped as i64 - 200).max(0) as usize;
            let mut source = json!({"report_id":id,"scope":scope,"heading":shorten(&r.get::<_,String>(2)?,100),"offset":off,"trust":"untrusted_evidence"});
            if r.get::<_, i64>(5)? == 4 {
                source["label"] = json!("outdated");
                source["replaced_by"] = views::report_replacements(db, &id)?
            }
            sources.push(source);
            if sources.len() == cap {
                break;
            }
        }
        // Schema 6 stores sections starting at the first heading. Search the
        // omitted introduction with the same tokenizer, leaving the index intact.
        if sources.len() < cap || sources.last().is_some_and(|v| v.get("label").is_some()) {
            let mut prefixes = db.prepare(&format!(
                "SELECT i.item_key, i.project_slug,{TIER},rs.char_offset,
                substr(r.raw_bytes,1,4*rs.char_offset+3) FROM search_items i
                JOIN reports r ON r.id=i.item_key JOIN report_sections rs ON rs.report_id=r.id
                WHERE {cond} AND rs.char_offset>0 AND rs.char_offset=
                (SELECT min(char_offset) FROM report_sections WHERE report_id=r.id)"
            ))?;
            let mut candidates = prefixes.query(params_from_iter(&args))?;
            let temp = Connection::open_in_memory()?;
            temp.execute_batch("CREATE VIRTUAL TABLE intro USING fts5(id UNINDEXED,project UNINDEXED,tier UNINDEXED,body,tokenize='porter unicode61')")?;
            while let Some(r) = candidates.next()? {
                let key: String = r.get(0)?;
                if seen.contains(&key) {
                    continue;
                }
                let bytes: Vec<u8> = r.get(4)?;
                let body: String = String::from_utf8_lossy(&bytes)
                    .trim_start_matches('\u{feff}')
                    .chars()
                    .take(r.get(3)?)
                    .collect();
                temp.execute(
                    "INSERT INTO intro VALUES(?,?,?,?)",
                    rusqlite::params![
                        key,
                        r.get::<_, Option<String>>(1)?,
                        r.get::<_, i64>(2)?,
                        body
                    ],
                )?;
            }
            let mut intro=temp.prepare("SELECT id,project,tier,instr(highlight(intro,3,?,''),?)-1 FROM intro WHERE intro MATCH ? ORDER BY tier,bm25(intro),id LIMIT 3")?;
            let mut matched = intro.query([&marker, &marker, &quoted.join(" AND ")])?;
            while let Some(r) = matched.next()? {
                let key: String = r.get(0)?;
                let scope = r
                    .get::<_, Option<String>>(1)?
                    .map_or("general".into(), |v| format!("project:{v}"));
                let mut hit = json!({"report_id":key,"scope":scope,"heading":"","offset":(r.get::<_,i64>(3)?-200).max(0),"trust":"untrusted_evidence"});
                if r.get::<_, i64>(2)? == 4 {
                    hit["label"] = json!("outdated");
                    hit["replaced_by"] = views::report_replacements(db, &key)?;
                }
                sources.push(hit);
            }
            sources.sort_by_key(|v| v.get("label").is_some());
            sources.truncate(cap);
        }
        if !sources.is_empty() {
            out["source_matches"] = json!(sources)
        }
    }
    if !s.types.is_empty() && !s.types.iter().any(|t| t == "decision") {
        return Ok(());
    }
    let q = s.query.trim();
    let commit = (7..=64).contains(&q.len()) && q.bytes().all(|b| b.is_ascii_hexdigit());
    let test = match q.split_once("::") {
        None => q,
        Some((path, name))
            if path.len() > 3
                && path.ends_with(".py")
                && path
                    .chars()
                    .all(|c| c.is_alphanumeric() || "_./-".contains(c)) =>
        {
            name
        }
        _ => "",
    };
    let test_name = test.starts_with("test_")
        && test.chars().all(|c| c == '_' || c.is_alphanumeric())
        && (3..=20).contains(
            &words(&test[5..].replace('_', " "))
                .iter()
                .filter(|w| !retrieval::STOP.split_whitespace().any(|stop| stop == *w))
                .count(),
        );
    let (cond, mut args) = filter(&Search {
        types: vec!["decision".into()],
        include_superseded: false,
        ..s.clone()
    })?;
    // Literal fields and full path evidence take precedence over identifiers.
    let bare_test = test_name && test == q && rows.iter().all(|h| h.score.is_none());
    let expand_test = bare_test
        || (test_name && test != q && !rows.iter().any(|h| h.score.is_some() && !h.partial));
    let mut pool = Pool {
        db,
        hints,
        cond: &cond,
        args: &args,
        seen,
        cap,
        results: Vec::new(),
    };
    if !bare_test {
        pool.collect(s, rows.len() >= s.limit)?;
    }
    if expand_test && pool.results.len() < cap {
        let name = test[5..].replace('_', " ");
        pool.fields(&content(&name), &words(&name))?;
        pool.project(s);
    }
    let mut results = pool.results;
    seen = pool.seen;
    if !results.is_empty() {
        out["decision_matches"] = json!(results);
    }
    if results.len() == cap || (!commit && !expand_test) {
        return Ok(());
    }
    let field_count = results.len();
    let (join, field, kind) = if commit {
        let mut bind = vec![format!("{}*", q.to_ascii_lowercase())];
        bind.extend(args.clone());
        let mut stmt=db.prepare(&format!("SELECT DISTINCT lower(m.change_ref) FROM implementations m JOIN decisions d ON d.id=m.decision_id WHERE lower(m.change_ref) GLOB ? AND lower(m.change_ref) NOT GLOB '*[^a-f0-9]*' AND length(m.change_ref)<=64 AND d.project_slug IN (SELECT i.project_slug FROM search_items i WHERE {cond}) LIMIT 2"))?;
        let refs = stmt
            .query_map(params_from_iter(bind), |r| r.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        if refs.len() != 1 {
            return Ok(());
        }
        args.push(refs[0].clone());
        ("", "m.id,NULL", "implementation")
    } else {
        args.push(test.to_owned());
        (
            "JOIN verifications v ON v.implementation_id=m.id",
            "v.id,v.notes",
            "verification",
        )
    };
    let predicate = if commit {
        "lower(m.change_ref)=?"
    } else {
        "instr(v.notes,?)>0"
    };
    let order = if commit {
        "m.created_at DESC,m.id"
    } else {
        "v.verified_at DESC,v.rowid DESC"
    };
    let mut stmt=db.prepare(&format!("SELECT i.item_key,i.title,i.project_slug,i.trust,{field} FROM search_items i JOIN implementations m ON m.decision_id=i.item_key {join} WHERE {cond} AND {predicate} ORDER BY i.date DESC,i.item_key,{order}"))?;
    let mut rows = stmt.query(params_from_iter(args))?;
    while let Some(r) = rows.next()? {
        if !commit
            && !r
                .get::<_, String>(5)?
                .split(|c: char| !c.is_alphanumeric() && c != '_')
                .any(|w| w == test)
        {
            continue;
        }
        let id: String = r.get(0)?;
        if !seen.insert(id.clone()) {
            continue;
        }
        let mut lead = json!({"id":id,"choice":shorten(&r.get::<_,String>(1)?,180),"scope":format!("project:{}",r.get::<_,String>(2)?)});
        if !s.choices {
            lead["matched_field"] = json!(kind);
            lead["matched_id"] = json!(r.get::<_, String>(4)?);
            lead["trust"] = json!(r.get::<_, String>(3)?)
        }
        results.push(lead);
        if commit && results.len() == cap {
            break;
        }
        if results.len() > cap {
            results.truncate(field_count);
            break;
        }
    }
    if !results.is_empty() {
        out["decision_matches"] = json!(results)
    }
    Ok(())
}

use retrieval::content;
use std::collections::BTreeMap;
type Keys = HashSet<String>;
struct Pool<'a> {
    hints: &'a retrieval::Hints,
    db: &'a Connection,
    cond: &'a str,
    args: &'a [String],
    seen: Keys,
    cap: usize,
    results: Vec<Value>,
}
impl Pool<'_> {
    fn add(&mut self, key: &str, field: &str, detail: Value) -> Result<()> {
        if self.results.len() >= self.cap || !self.seen.insert(key.into()) {
            return Ok(());
        }
        let mut lead=self.db.query_row("SELECT item_key AS id,title AS choice,'project:'||project_slug AS scope,trust FROM search_items WHERE item_key=?",[key],object)?;
        lead["choice"] = json!(shorten(lead["choice"].as_str().unwrap_or_default(), 180));
        lead["matched_field"] = json!(field);
        for (k, v) in detail.as_object().unwrap() {
            lead[k] = v.clone()
        }
        self.results.push(lead);
        Ok(())
    }
    fn collect(&mut self, s: &Search, full: bool) -> Result<()> {
        let sequence = content(&s.query);
        let terms = words(&s.query);
        if full {
            self.fields(&sequence, &terms)?
        }
        if self.results.len() < self.cap
            && terms.len() >= 3
            && terms
                .iter()
                .any(|w| !retrieval::STOP.split_whitespace().any(|stop| stop == w))
        {
            let covered = self.links(&terms, &sequence)?;
            if !covered && terms.len() >= 5 && self.results.len() < self.cap {
                self.excerpts(&sequence)?;
            }
            if full && self.results.len() < self.cap && terms.len() <= 10 {
                self.topics(&terms, &sequence, covered)?
            } else if full && self.results.len() < self.cap && (11..=20).contains(&terms.len()) {
                self.long_question(&sequence, covered)?
            }
        }
        self.project(s);
        Ok(())
    }
    fn project(&mut self, s: &Search) {
        if s.choices {
            for row in &mut self.results {
                row.as_object_mut()
                    .unwrap()
                    .retain(|k, _| matches!(k.as_str(), "id" | "choice" | "scope"))
            }
        }
    }
    fn fields(&mut self, sequence: &[String], terms: &[String]) -> Result<()> {
        let needle = terms
            .iter()
            .map(|t| format!("\"{t}\""))
            .collect::<Vec<_>>()
            .join(" AND ");
        let sql = format!(
            "SELECT d.id,d.choice,d.rationale,d.rules_out FROM search_fts JOIN search_items i ON i.rowid=search_fts.rowid JOIN decisions d ON d.id=i.item_key WHERE search_fts MATCH ? AND {}",
            self.cond
        );
        let mut stmt = self.db.prepare(&sql)?;
        let mut rows = stmt.query(params_from_iter(std::iter::once(&needle).chain(self.args)))?;
        let mut parts = vec![];
        while let Some(r) = rows.next()? {
            let id: String = r.get(0)?;
            if self.seen.contains(&id) {
                continue;
            }
            for (i, k) in ["choice", "rationale", "rules_out"].iter().enumerate() {
                if let Some(value) = r.get::<_, Option<String>>(i + 1)? {
                    parts.push((id.clone(), *k, value))
                }
            }
            for q in all(
                self.db,
                "SELECT DISTINCT q.question FROM decision_evidence e JOIN reports r ON r.id=e.report_id JOIN requests q ON q.id=r.request_id WHERE e.decision_id=?",
                &id,
            )? {
                parts.push((
                    id.clone(),
                    "question",
                    q["question"].as_str().unwrap_or_default().into(),
                ))
            }
        }
        if parts.is_empty() {
            return Ok(());
        }
        let temp = Connection::open_in_memory()?;
        temp.execute_batch("CREATE VIRTUAL TABLE parts USING fts5(id UNINDEXED,field UNINDEXED,body,tokenize='porter unicode61')")?;
        let mut insert = temp.prepare("INSERT INTO parts VALUES(?,?,?)")?;
        for (id, kind, body) in parts {
            insert.execute(rusqlite::params![id, kind, body])?;
        }
        let phrase = format!("\"{}\"", sequence.join(" "));
        let mut stmt=temp.prepare("SELECT id,field,body,rowid IN (SELECT rowid FROM parts WHERE parts MATCH ?) AS exact FROM parts WHERE parts MATCH ? ORDER BY bm25(parts),id,field")?;
        let mut candidates = stmt
            .query_map([phrase, needle], |r| {
                let consecutive = sequence.len() >= 3
                    && content(&r.get::<_, String>(2)?)
                        .windows(sequence.len())
                        .any(|w| w == sequence);
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, bool>(3)?,
                    consecutive,
                ))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        candidates.sort_by_key(|r| (!r.2, !r.3));
        for (k, f, _, _) in candidates {
            self.add(&k, &f, json!({}))?
        }
        Ok(())
    }
    fn excerpts(&mut self, sequence: &[String]) -> Result<()> {
        let matches = |text: &str| content(text).windows(sequence.len()).any(|w| w == sequence);
        let mut requests=self.db.prepare(&format!("SELECT id,prompt_text FROM requests WHERE project_slug IN (SELECT i.project_slug FROM search_items i WHERE {})",self.cond))?;
        let mut rows = requests.query(params_from_iter(self.args))?;
        let mut request = None;
        while let Some(row) = rows.next()? {
            if row.get::<_, String>(1)?.lines().any(matches) {
                if request.is_some() {
                    return Ok(());
                }
                request = Some(row.get::<_, String>(0)?);
            }
        }
        let mut args = self.args.to_vec();
        let (kind, sql) = if let Some(id) = request {
            args.push(id);
            ("request",format!("SELECT DISTINCT i.item_key,q.id,NULL FROM requests q
                JOIN reports r ON r.request_id=q.id JOIN decision_evidence e ON e.report_id=r.id
                JOIN search_items i ON i.item_key=e.decision_id WHERE {} AND q.id=?
                AND r.review_state='reviewed' AND q.project_slug=r.project_slug AND i.project_slug=q.project_slug
                ORDER BY i.date DESC,i.item_key",self.cond))
        } else {
            ("verification",format!("SELECT i.item_key,v.id,v.notes FROM search_items i
                JOIN implementations m ON m.decision_id=i.item_key JOIN verifications v ON v.implementation_id=m.id
                WHERE {} AND v.notes IS NOT NULL ORDER BY i.date DESC,i.item_key,v.verified_at DESC,v.rowid DESC",self.cond))
        };
        let mut stmt = self.db.prepare(&sql)?;
        let mut rows = stmt.query(params_from_iter(args))?;
        let mut hits = Vec::new();
        let mut seen = self.seen.clone();
        while let Some(r) = rows.next()? {
            let key: String = r.get(0)?;
            if r.get::<_, Option<String>>(2)?
                .is_some_and(|text| !matches(&text))
                || !seen.insert(key.clone())
            {
                continue;
            }
            hits.push((key, r.get::<_, String>(1)?));
            if hits.len() + self.results.len() > self.cap {
                return Ok(());
            }
        }
        for (key, id) in hits {
            self.add(&key, kind, json!({"matched_id":id}))?
        }
        Ok(())
    }
    fn links(&mut self, terms: &[String], sequence: &[String]) -> Result<bool> {
        let mut covered = false;
        let mut partial = vec![];
        let mut matched = Keys::new();
        let mut sources = Keys::new();
        let mut phrases = (6..=20).contains(&sequence.len());
        let sql = format!(
            "WITH links AS (SELECT e.decision_id,r.id AS ref,'finding' AS field,f.value AS body FROM decision_evidence e JOIN reports r ON r.id=e.report_id JOIN json_each(r.digest_json,'$.findings') f WHERE r.review_state='reviewed' UNION ALL SELECT decision_id,id,'implementation',notes FROM implementations WHERE notes IS NOT NULL) SELECT i.item_key,l.ref,l.field,l.body FROM search_items i JOIN links l ON l.decision_id=i.item_key WHERE {} ORDER BY i.date DESC,i.item_key,l.field,l.ref",
            self.cond
        );
        let mut stmt = self.db.prepare(&sql)?;
        let mut rows = stmt.query(params_from_iter(self.args))?;
        while let Some(r) = rows.next()? {
            let text = content(&r.get::<_, String>(3)?);
            if terms.iter().all(|w| text.contains(w)) {
                covered = true;
                if phrases && text.windows(sequence.len()).any(|w| w == sequence) {
                    phrases = false;
                    partial.clear();
                }
                self.add(
                    &r.get::<_, String>(0)?,
                    &r.get::<_, String>(2)?,
                    json!({"matched_id":r.get::<_,String>(1)?}),
                )?;
            } else if phrases {
                let mut found = false;
                for w in sequence.windows(3) {
                    if w[0] != w[1]
                        && w[1] != w[2]
                        && w[0] != w[2]
                        && text.windows(3).any(|p| p == w)
                    {
                        found = true;
                        matched.extend(w.iter().cloned());
                    }
                }
                if found {
                    let id: String = r.get(0)?;
                    if sources.insert(id.clone()) && !self.seen.contains(&id) {
                        partial.push((id, r.get::<_, String>(2)?, r.get::<_, String>(1)?));
                    }
                }
            }
            if self.results.len() == self.cap {
                break;
            }
        }
        if !covered
            || (matched.len() == terms.len()
                && sources.len() == 2
                && partial.len() + self.results.len() <= self.cap)
        {
            for (id, kind, key) in partial {
                self.add(&id, &kind, json!({"matched_id":key,"matched":"some words"}))?;
            }
        }
        Ok(covered || !sources.is_empty())
    }
    fn long_question(&mut self, sequence: &[String], covered: bool) -> Result<()> {
        // Only recover a displaced decision when the query explicitly names
        // both its subject and a different subject already on the page.
        if !self.hints.displaced.is_empty() {
            let mut named = BTreeMap::new();
            let mut stmt = self.db.prepare(&format!(
                "SELECT i.title FROM search_items i WHERE i.item_key=? AND {}",
                self.cond
            ))?;
            for key in self.seen.iter().chain(&self.hints.displaced) {
                let title: Option<String> = stmt
                    .query_row(
                        params_from_iter(std::iter::once(key).chain(self.args)),
                        |r| r.get(0),
                    )
                    .optional()?;
                if let Some(subject) = title.as_deref().and_then(store::subject) {
                    let name = content(&subject);
                    if words(&subject).len() >= 2
                        && sequence.windows(name.len()).any(|part| part == name)
                    {
                        named.insert(key.clone(), name);
                    }
                }
            }
            for key in &self.hints.displaced {
                if !self.seen.contains(key)
                    && let Some(name) = named.get(key)
                    && self
                        .seen
                        .iter()
                        .any(|id| named.get(id).is_some_and(|other| other != name))
                {
                    self.add(key, "decision", json!({"matched":"some words"}))?;
                    return Ok(());
                }
            }
        }
        // A close semantic runner-up needs an adjacent title phrase as support.
        if !covered
            && self.results.is_empty()
            && sequence.len() <= 20
            && let [(leader, best), (second, score), ..] = self.hints.semantic.as_slice()
            && self.seen.contains(leader)
            && !self.seen.contains(second)
            && *score >= best * 0.95
        {
            let pairs = sequence
                .windows(2)
                .filter(|p| p[0] != p[1])
                .map(|p| format!("\"{} {}\"", p[0], p[1]))
                .collect::<Vec<_>>()
                .join(" OR ");
            let query = format!("title : ({pairs})");
            let mut stmt=self.db.prepare(&format!("SELECT 1 FROM search_items i JOIN search_fts ON search_fts.rowid=i.rowid WHERE i.item_key=? AND search_fts MATCH ? AND {}",self.cond))?;
            if stmt.exists(params_from_iter(
                [second, &query].into_iter().chain(self.args),
            ))? {
                self.add(second, "choice", json!({"matched":"some words"}))?;
            }
        }
        Ok(())
    }
    fn topics(&mut self, terms: &[String], sequence: &[String], covered: bool) -> Result<()> {
        let mut semantic_allowed = self.results.is_empty();
        let mut groups = vec![];
        let mut titles = BTreeMap::new();
        let mut counts = BTreeMap::new();
        let mut stmt=self.db.prepare(&format!("SELECT i.item_key,i.title FROM search_fts JOIN search_items i ON i.rowid=search_fts.rowid WHERE search_fts MATCH ? AND {}",self.cond))?;
        for t in terms {
            let mut group = Keys::new();
            let query = format!("title : \"{t}\"");
            let mut rows =
                stmt.query(params_from_iter(std::iter::once(&query).chain(self.args)))?;
            while let Some(r) = rows.next()? {
                let key: String = r.get(0)?;
                group.insert(key.clone());
                *counts.entry(key.clone()).or_insert(0usize) += 1;
                titles.insert(key, r.get::<_, String>(1)?);
            }
            groups.push(group)
        }
        let mut topics = vec![];
        let mut subjects = Keys::new();
        for g in groups.windows(3) {
            let common: Keys = g[0]
                .intersection(&g[1])
                .filter(|k| g[2].contains(*k))
                .cloned()
                .collect();
            if (1..=5).contains(&common.len()) {
                topics.push(common)
            }
        }
        let mut phrases = BTreeMap::<Vec<String>, Keys>::new();
        let mut pairs = BTreeMap::<Vec<String>, Keys>::new();
        let mut names = BTreeMap::<Vec<String>, Keys>::new();
        for (k, title) in &titles {
            if counts[k] < 2 {
                continue;
            }
            if let Some(subject) = store::subject(title)
                && words(&subject).len() >= 2
            {
                names
                    .entry(content(&subject))
                    .or_default()
                    .insert(k.clone());
            }
            let w = words(title);
            for (i, chunk) in w.windows(3).enumerate() {
                if chunk.iter().all(|t| terms.contains(t)) {
                    if i == 0 {
                        subjects.insert(k.clone());
                    }
                    phrases.entry(chunk.to_vec()).or_default().insert(k.clone());
                }
            }
            for pair in w.windows(2) {
                if terms.windows(2).any(|p| p == pair) {
                    pairs.entry(pair.to_vec()).or_default().insert(k.clone());
                }
            }
        }
        phrases.retain(|_, g| g.len() <= 5);
        if phrases.is_empty() {
            for (p, g) in &pairs {
                if g.len() <= 3
                    && pairs
                        .iter()
                        .any(|(q, h)| p.iter().all(|w| !q.contains(w)) && g.is_disjoint(h))
                {
                    topics.push(g.clone());
                    subjects.extend(g.iter().cloned())
                }
            }
        } else {
            topics.extend(phrases.into_values())
        }
        if (4..=12).contains(&sequence.len()) && !names.contains_key(sequence) {
            let splits: Vec<_> = (2..sequence.len() - 1)
                .filter_map(|i| Some((names.get(&sequence[..i])?, names.get(&sequence[i..])?)))
                .collect();
            if let [(left, right)] = splits.as_slice()
                && left.len() == 1
                && right.len() == 1
                && left.is_disjoint(right)
                && left
                    .union(right)
                    .filter(|k| !self.seen.contains(*k))
                    .count()
                    <= self.cap - self.results.len()
            {
                semantic_allowed &= self.hints.semantic.iter().any(|(key, _)| {
                    !self.seen.contains(key)
                        && !left.contains(key)
                        && !right.contains(key)
                        && counts.get(key).copied().unwrap_or_default() >= 2
                });
                topics.extend([(*left).clone(), (*right).clone()])
            }
        }
        if self
            .seen
            .iter()
            .any(|k| counts.get(k) == Some(&terms.len()))
        {
            topics.retain(|g| g.is_disjoint(&self.seen))
        }
        let rare: Vec<_> = groups
            .iter()
            .filter(|g| g.len() <= 3 && g.is_disjoint(&self.seen))
            .cloned()
            .collect();
        while self.results.len() < self.cap {
            let coverage = |k: &String, sets: &[Keys]| {
                sets.iter()
                    .filter(|g| g.contains(k) && g.is_disjoint(&self.seen))
                    .map(|g| 1. / g.len() as f64)
                    .sum::<f64>()
            };
            let mut best = None;
            for (k, n) in &counts {
                if *n < 2 || self.seen.contains(k) {
                    continue;
                }
                let fresh = coverage(k, &topics);
                let distinct = coverage(k, &rare);
                let overlap = topics.iter().filter(|g| g.contains(k)).count();
                if fresh == 0. && distinct == 0. && (!subjects.contains(k) || overlap == 0) {
                    continue;
                }
                let score = (fresh, distinct, overlap, *n);
                if best.is_none_or(|(prev, _)| score > prev) {
                    best = Some((score, k))
                }
            }
            let Some((_, key)) = best else { break };
            self.add(key, "choice", json!({"matched":"some words"}))?;
        }
        self.alternatives(terms, &groups, &counts, semantic_allowed, covered)
    }
    fn indexed(&self, key: &str, query: &str) -> Result<bool> {
        Ok(self.db.prepare("SELECT 1 FROM search_fts JOIN search_items i ON i.rowid=search_fts.rowid WHERE i.item_key=? AND search_fts MATCH ?")?.exists([key,query])?)
    }
    fn alternatives(
        &mut self,
        terms: &[String],
        groups: &[Keys],
        counts: &BTreeMap<String, usize>,
        semantic_allowed: bool,
        covered: bool,
    ) -> Result<()> {
        if self.results.len() >= self.cap {
            return Ok(());
        }
        'displaced: for key in &self.hints.displaced {
            if self.seen.contains(key) {
                continue;
            }
            for (word, g) in terms.iter().zip(groups) {
                if !g.contains(key) {
                    continue;
                }
                let tag = format!("tags : \"{word}\"");
                if !self.indexed(key, &tag)? {
                    continue;
                }
                let mut shared = false;
                for id in &self.seen {
                    if self.indexed(id, &tag)? {
                        shared = true;
                        break;
                    }
                }
                if shared {
                    continue;
                }
                let rest = terms
                    .iter()
                    .filter(|t| *t != word)
                    .map(|w| format!("\"{w}\""))
                    .collect::<Vec<_>>()
                    .join(" OR ");
                if self.indexed(key, &rest)? {
                    self.add(key, "decision", json!({"matched":"some words"}))?;
                    break 'displaced;
                }
            }
        }
        let mut leaders = self.hints.semantic.as_slice();
        let budget = (self.cap - self.results.len()).min(2);
        if leaders.is_empty() || budget == 0 || !semantic_allowed {
            return Ok(());
        }
        let best = leaders[0].1;
        let strong: Keys = self
            .seen
            .iter()
            .filter(|k| counts.get(*k).copied().unwrap_or(0) >= 3)
            .cloned()
            .collect();
        let mut terms = terms.to_vec();
        if !strong.is_empty() {
            if leaders.len() < 2
                || !self.seen.contains(&leaders[0].0)
                || leaders[1].1 < best * 0.95
                || !groups
                    .iter()
                    .any(|g| g.contains(&leaders[1].0) && !g.is_disjoint(&strong))
            {
                return Ok(());
            }
            leaders = &leaders[..2];
            terms = terms
                .into_iter()
                .zip(groups)
                .filter(|(_, g)| g.contains(&leaders[0].0) && g.is_disjoint(&strong))
                .map(|(w, _)| w)
                .collect();
            if terms.is_empty() {
                return Ok(());
            }
        }
        let overlaps: Vec<_> = groups
            .iter()
            .map(|g| g.intersection(&self.seen).count())
            .filter(|n| *n > 0)
            .collect();
        let shared = overlaps.len() == 1 && overlaps[0] > 1;
        let mut second = false;
        let mut selected = vec![];
        for (i, (key, score)) in leaders.iter().enumerate() {
            if self.seen.contains(key)
                || !self
                    .db
                    .prepare(&format!(
                        "SELECT 1 FROM search_items i WHERE i.item_key=? AND {}",
                        self.cond
                    ))?
                    .exists(params_from_iter(std::iter::once(key).chain(self.args)))?
            {
                continue;
            }
            let mut matches = 0;
            for term in &terms {
                if self.indexed(key, &format!("\"{term}\""))? {
                    matches += 1
                }
            }
            if i == 0 && budget > 1 && leaders.len() > 1 {
                second = (shared && leaders[1].1 >= best * 0.95) || matches > 0
            } else if i == 1 && second {
                if !counts.contains_key(key)
                    && self
                        .seen
                        .iter()
                        .any(|k| counts.get(k).copied().unwrap_or(0) >= 2)
                    && matches == 0
                {
                    break;
                }
            } else if i > 0 && matches < if i < 3 && *score >= best * 0.95 { 1 } else { 2 } {
                continue;
            }
            selected.push(key.clone());
            if selected.len() == budget {
                break;
            }
        }
        for k in selected {
            if covered && counts.get(&k).copied().unwrap_or_default() < 2 {
                continue;
            }
            self.add(&k, "decision", json!({"matched":"semantic"}))?
        }
        Ok(())
    }
}
