use super::*;
use rusqlite::params_from_iter;
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};

#[derive(Clone, Deserialize, Debug)]
pub struct Vector {
    pub model: String,
    pub values: Vec<f32>,
}
#[derive(Clone, Deserialize, Debug)]
#[serde(default, deny_unknown_fields)]
pub struct Search {
    pub query: String,
    pub project: Option<String>,
    pub scope: Option<String>,
    pub types: Vec<String>,
    pub tags: Vec<String>,
    pub choices: bool,
    pub compact: bool,
    pub include_superseded: bool,
    pub limit: usize,
}
impl Default for Search {
    fn default() -> Self {
        Self {
            query: String::new(),
            project: None,
            scope: None,
            types: vec![],
            tags: vec![],
            choices: false,
            compact: false,
            include_superseded: true,
            limit: 10,
        }
    }
}
#[derive(Debug, Serialize)]
pub struct Hit {
    pub id: String,
    pub item_type: String,
    pub scope: String,
    pub title: String,
    pub snippet: String,
    pub tier: i32,
    pub partial: bool,
    pub score: Option<f64>,
    pub vector_score: Option<f64>,
    pub keyword_rank: Option<usize>,
    pub vector_rank: Option<usize>,
    pub date: Option<String>,
    pub trust: String,
    pub tags: Vec<String>,
}
impl Hit {
    fn fusion(&self) -> f64 {
        [self.keyword_rank, self.vector_rank]
            .into_iter()
            .flatten()
            .map(|rank| 1. / (60 + rank) as f64)
            .sum()
    }
}
pub(crate) const STOP: &str = "a about an and are as at be by can could do does for from how i if in into is it its me my of on or our should so that the this to was we what when where which who why will with would you your";
pub(crate) fn words(q: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    content(q)
        .into_iter()
        .filter(|w| seen.insert(w.clone()))
        .collect()
}
pub(crate) fn content(q: &str) -> Vec<String> {
    let lower = q.to_lowercase();
    let mut terms: Vec<_> = lower
        .split(|c: char| !c.is_alphanumeric() && c != '_')
        .filter(|s| !s.trim_matches('_').is_empty())
        .map(str::to_owned)
        .collect();
    let stop = |s: &String| STOP.split_whitespace().any(|w| w == s);
    if !terms.iter().all(stop) {
        terms.retain(|s| !stop(s))
    }
    terms
}
pub(crate) fn tag(s: &str) -> String {
    s.trim()
        .trim_matches(['#', '`', '*', '\'', '"'])
        .split_whitespace()
        .collect::<Vec<_>>()
        .join("-")
        .to_lowercase()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || "+#.-".contains(*c))
        .collect::<String>()
        .trim_matches(['-', '.'])
        .chars()
        .take(40)
        .collect()
}
pub(crate) const TIER: &str = "CASE WHEN i.item_type IN ('finding','unreviewed_report') AND EXISTS(SELECT 1 FROM decision_evidence e WHERE e.report_id=i.item_key) AND NOT EXISTS(SELECT 1 FROM decision_evidence e JOIN decisions d ON d.id=e.decision_id WHERE e.report_id=i.item_key AND d.status='active') THEN 4 WHEN i.item_type='active_decision' THEN 1 WHEN i.item_type='finding' THEN 2 WHEN i.item_type='superseded_decision' THEN 4 ELSE 3 END";
// Never derive a record's authority from the denormalized search index alone.
pub(crate) const SOURCE_SCOPE: &str = "CASE
 WHEN i.item_type IN ('active_decision','superseded_decision') THEN
   i.scope='project' AND EXISTS (SELECT 1 FROM decisions d WHERE d.id=i.item_key
      AND d.project_slug=i.project_slug AND i.item_type=d.status||'_decision')
 WHEN i.item_type IN ('finding','unreviewed_report') THEN
   EXISTS (SELECT 1 FROM reports r WHERE r.id=i.item_key AND r.scope_type=i.scope
      AND r.project_slug IS i.project_slug)
 WHEN i.item_type='request' THEN EXISTS (SELECT 1 FROM requests q WHERE q.id=i.item_key
      AND q.scope_type=i.scope AND q.project_slug IS i.project_slug)
 ELSE 1 END";
pub(crate) fn filter(s: &Search) -> Result<(String, Vec<String>)> {
    if !(1..=500).contains(&s.limit) {
        return Err(Error::Invalid("--limit must be between 1 and 500".into()));
    }
    let mut args = vec![];
    let mut clauses = vec![];
    match (s.scope.as_deref(), &s.project) {
        (None | Some("project"), Some(p)) if !p.is_empty() => {
            clauses.push("i.scope='project' AND i.project_slug=?".to_owned());
            args.push(p.clone())
        }
        (Some("general"), None) => clauses.push("i.scope='personal'".into()),
        (None | Some("all"), None) => {}
        _ => return Err(Error::Invalid("invalid project scope".into())),
    }
    clauses.push(SOURCE_SCOPE.into());
    let mut types = vec![];
    if s.choices && (s.project.is_none() || s.types.iter().any(|t| t != "decision")) {
        return Err(Error::Invalid(
            "--choices requires a single project and decision type".into(),
        ));
    }
    for ty in &s.types {
        if !["decision", "report", "finding"].contains(&ty.as_str()) {
            return Err(Error::Invalid("invalid type".into()));
        }
    }
    let wanted = |t: &str| s.types.is_empty() || s.types.iter().any(|n| n == t);
    if wanted("decision") {
        types.push("'active_decision'");
        if s.include_superseded {
            types.push("'superseded_decision'")
        }
    }
    if !s.choices && wanted("report") {
        types.extend(["'unreviewed_report'", "'request'"])
    }
    if !s.choices && wanted("finding") {
        types.push("'finding'")
    }
    clauses.push(format!("i.item_type IN ({})", types.join(",")));
    for t in &s.tags {
        clauses.push("EXISTS(SELECT 1 FROM json_each(i.tags_json) WHERE value=?)".into());
        args.push(tag(t))
    }
    Ok((clauses.join(" AND "), args))
}
fn row(r: &rusqlite::Row<'_>) -> rusqlite::Result<Hit> {
    let snippet: String = r.get("snip")?;
    let body: String = r.get("body")?;
    let snippet = if matches!(snippet.trim(), "" | "…") {
        &body
    } else {
        &snippet
    };
    Ok(Hit {
        id: r.get("item_key")?,
        item_type: r.get("item_type")?,
        scope: match r.get::<_, Option<String>>("project_slug")? {
            Some(p) => format!("project:{p}"),
            None => "general".into(),
        },
        title: r.get("title")?,
        snippet: shorten(snippet, 200),
        tier: r.get("tier")?,
        partial: r.get("partial")?,
        score: r.get("score")?,
        vector_score: None,
        keyword_rank: None,
        vector_rank: None,
        date: r.get("date")?,
        trust: r.get("trust")?,
        tags: serde_json::from_str(&r.get::<_, String>("tags_json")?)
            .map_err(|_| rusqlite::Error::InvalidQuery)?,
    })
}
fn sum(it: impl Iterator<Item = f64>) -> f64 {
    let (mut total, mut correction) = (0f64, 0f64);
    for n in it {
        let next = total + n;
        correction += if total.abs() >= n.abs() {
            (total - next) + n
        } else {
            (n - next) + total
        };
        total = next;
    }
    total + correction
}
fn vector_filter(s: &Search, cond: &str, args: &[String]) -> (String, Vec<String>) {
    let mut params = vec![];
    let mut clauses = vec!["vec IS NOT NULL".to_owned()];
    if let Some(p) = &s.project {
        clauses.push("scope='project' AND project_slug=?".into());
        params.push(p.clone())
    } else if s.scope.as_deref() == Some("general") {
        clauses.push("scope='personal'".into())
    }
    if s.choices || !s.types.is_empty() || !s.tags.is_empty() || !s.include_superseded {
        clauses.push(format!("(CASE WHEN node_type='section' THEN substr(node_key,5,instr(substr(node_key,5),':')-1) ELSE node_key END) IN (SELECT i.item_key FROM search_items i WHERE {cond})"));
        params.extend_from_slice(args)
    }
    (clauses.join(" AND "), params)
}
pub(crate) fn has_vectors(db: &Connection, s: &Search) -> Result<bool> {
    let (cond, args) = filter(s)?;
    let (condition, params) = vector_filter(s, &cond, &args);
    Ok(db
        .prepare(&format!("SELECT 1 FROM graph_nodes WHERE {condition}"))?
        .exists(params_from_iter(params))?)
}
fn scores(
    db: &Connection,
    s: &Search,
    v: &Vector,
    cond: &str,
    args: &[String],
) -> Result<Vec<(String, f64)>> {
    if v.values.is_empty() || v.values.iter().any(|x| !x.is_finite()) {
        return Err(Error::Invalid("invalid query vector".into()));
    }
    let (condition, mut params) = vector_filter(s, cond, args);
    params.push(v.model.clone());
    let sql = format!(
        "SELECT node_key,weight,vec FROM graph_nodes WHERE {} AND embed_model=? AND length(vec)={}",
        condition,
        v.values.len() * 4
    );
    let mut stmt = db.prepare(&sql)?;
    let mut rows = stmt.query(params_from_iter(params))?;
    let a: Vec<_> = v.values.iter().map(|&x| x as f64).collect();
    let norm = sum(a.iter().map(|x| x * x)).sqrt();
    let mut result: Vec<(String, f64)> = vec![];
    let mut positions: HashMap<String, usize> = HashMap::new();
    while let Some(r) = rows.next()? {
        let id: String = r.get(0)?;
        let weight: f64 = r.get(1)?;
        let blob = r
            .get_ref(2)?
            .as_blob()
            .map_err(|_| Error::Invalid("invalid stored vector".into()))?;
        let b = blob
            .as_chunks::<4>()
            .0
            .iter()
            .map(|p| f32::from_ne_bytes(*p) as f64);
        let dot = sum(b.clone().zip(&a).map(|(x, y)| x * y));
        let den = norm * sum(b.map(|x| x * x)).sqrt();
        if den == 0. || dot <= 0. {
            continue;
        }
        let score = dot / den * weight;
        if !score.is_finite() || score <= 0. {
            continue;
        }
        let key = id
            .strip_prefix("sec:")
            .and_then(|s| s.split(':').next())
            .unwrap_or(&id)
            .to_owned();
        if let Some(&i) = positions.get(&key) {
            result[i].1 = result[i].1.max(score)
        } else {
            positions.insert(key.clone(), result.len());
            result.push((key, score))
        }
    }
    result.sort_by(|a, b| b.1.total_cmp(&a.1));
    Ok(result)
}
impl Mima {
    pub fn rank(&self, s: &Search, v: Option<&Vector>) -> Result<Vec<Hit>> {
        let tx = self.db.unchecked_transaction()?;
        let page = rank(&tx, s, v, &mut Hints::default())?;
        tx.commit()?;
        Ok(page)
    }
}
#[derive(Default)]
pub(crate) struct Hints {
    pub semantic: Vec<(String, f64)>,
    pub displaced: Vec<String>,
}
pub(crate) fn rank(
    db: &Connection,
    s: &Search,
    v: Option<&Vector>,
    hints: &mut Hints,
) -> Result<Vec<Hit>> {
    let limit = s.limit;
    let (cond, args) = filter(s)?;
    let terms: Vec<_> = words(&s.query).iter().map(|w| format!("\"{w}\"")).collect();
    let mut bind = vec![];
    let browse = format!(
        "SELECT i.*,{TIER} tier,NULL score,'' snip,f.body,0 partial FROM search_items i JOIN search_fts f ON f.rowid=i.rowid WHERE {cond}"
    );
    let sql = if terms.is_empty() {
        format!("{browse} ORDER BY tier,i.date DESC,i.item_key LIMIT {limit}")
    } else {
        bind.extend([terms.join(" AND "), terms.join(" OR ")]);
        format!(
            "SELECT i.*,{TIER} tier,bm25(search_fts,4.0,1.0,10.0,10.0) score,snippet(search_fts,-1,'','','…',32) snip,search_fts.body,(search_fts.rowid NOT IN (SELECT rowid FROM search_fts WHERE search_fts MATCH ?)) partial FROM search_fts JOIN search_items i ON i.rowid=search_fts.rowid WHERE search_fts MATCH ? AND {cond} ORDER BY partial,tier,score,i.date DESC,i.item_key LIMIT {limit}"
        )
    };
    bind.extend_from_slice(&args);
    let mut hits = db
        .prepare(&sql)?
        .query_map(params_from_iter(bind), row)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    if terms.is_empty() {
        return Ok(hits);
    }
    for (i, h) in hits.iter_mut().enumerate() {
        h.keyword_rank = Some(i + 1)
    }
    let Some(vector) = v else { return Ok(hits) };
    let ordered = scores(db, s, vector, &cond, &args)?;
    if ordered.is_empty() {
        return Ok(hits);
    }
    let keywords: HashSet<_> = hits.iter().map(|h| h.id.as_str()).collect();
    let extra: Vec<_> = ordered
        .iter()
        .filter(|(k, _)| !keywords.contains(k.as_str()))
        .take(limit)
        .map(|(k, _)| k.clone())
        .collect();
    if !extra.is_empty() {
        let sql = format!(
            "{} AND i.item_key IN ({})",
            browse.replace("0 partial", "1 partial"),
            vec!["?"; extra.len()].join(",")
        );
        let mut params = args;
        params.extend(extra);
        hits.extend(
            db.prepare(&sql)?
                .query_map(params_from_iter(params), row)?
                .collect::<rusqlite::Result<Vec<_>>>()?,
        )
    }
    let first_keywords: Vec<_> = hits
        .iter()
        .take(5)
        .filter(|h| h.keyword_rank.is_some())
        .map(|h| h.id.clone())
        .collect();
    let leaders: Vec<_> = ordered.iter().take(5).cloned().collect();
    let ranks: HashMap<_, _> = ordered
        .into_iter()
        .enumerate()
        .map(|(i, (k, x))| (k, (i + 1, x)))
        .collect();
    for h in &mut hits {
        if let Some(&(i, x)) = ranks.get(&h.id) {
            h.vector_rank = Some(i);
            h.vector_score = Some(x)
        }
    }
    hits.sort_by(|a, b| {
        (a.partial, a.tier)
            .cmp(&(b.partial, b.tier))
            .then_with(|| b.fusion().total_cmp(&a.fusion()))
            .then_with(|| {
                a.score
                    .unwrap_or_default()
                    .total_cmp(&b.score.unwrap_or_default())
            })
    });
    if limit >= 3 && hits.iter().filter(|h| h.tier < 3).count() >= limit / 2 {
        let mut low = 0;
        hits.retain(|h| {
            if h.tier < 3 {
                return true;
            }
            low += 1;
            low <= 2.max(limit / 2)
        })
    }
    hits.truncate(limit);
    if !hits.is_empty() && hits.iter().all(|h| h.partial) {
        hints.displaced = first_keywords
            .into_iter()
            .filter(|k| {
                k.starts_with("dec_") && !ranks.contains_key(k) && !hits.iter().any(|h| h.id == *k)
            })
            .collect();
        if let Some(floor) = hits
            .iter()
            .filter(|h| h.item_type == "active_decision")
            .filter_map(|h| h.vector_score)
            .min_by(f64::total_cmp)
        {
            hints.semantic = leaders
                .into_iter()
                .filter(|(k, score)| k.starts_with("dec_") && *score > floor)
                .collect();
        }
    }
    Ok(hits)
}
