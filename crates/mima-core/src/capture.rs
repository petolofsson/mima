use super::*;
use std::env;

pub(super) const MAX: usize = 20 * 1024 * 1024;

static PREFIX: LazyLock<String> = LazyLock::new(|| {
    if let Some(home) = env::var_os("HOME")
        && let Ok(old) =
            std::fs::read_to_string(Path::new(&home).join(".config/mima/previous-name"))
    {
        let old = old.trim();
        if (1..=64).contains(&old.len()) && old.bytes().all(|c| c.is_ascii_lowercase()) {
            return format!("(?:mima|{old})");
        }
    }
    "mima".into()
});
const ID: &str = r"req_(?:[0-9a-f-]{36}|[2-9a-hjkmnp-z]{8})";
static LINE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&r"(?i)^\s*(?:>\s*)*(?:(?:[-*+]|\d{1,3}[.)])\s+)?(?:#{1,6}\s+)?[*_`]{0,3}PREFIX[- ]?request(?:[- ]?(start|end))?[*_`]{0,3}\s*:\s*[*_`]{0,3}\s*[*_`]{0,3}(ID)\s*[*_`]{0,3}\.?[*_`]{0,3}\s*$".replace("PREFIX",&PREFIX).replace("ID",ID)).unwrap()
});
static META: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        &r"(?i)^[\s>*_`#+-]*PREFIX-(summary|tags)[*_`\s]*:[*_`\s]*(.*?)[\s*_`]*$"
            .replace("PREFIX", &PREFIX),
    )
    .unwrap()
});
fn clean(line: &str) -> std::borrow::Cow<'_, str> {
    if line.is_ascii() && !line.contains('\\') {
        return line.into();
    }
    line.replace(
        ['\u{200b}', '\u{200c}', '\u{200d}', '\u{2060}', '\u{feff}'],
        "",
    )
    .replace(
        ['\u{a0}', '\u{202f}', '\u{2007}', '\u{2009}', '\u{200a}'],
        " ",
    )
    .replace(['‐', '‑', '‒', '–', '—', '―', '−'], "-")
    .replace("\\-", "-")
    .replace("req\\_", "req_")
    .into()
}
pub(super) fn meta(line: &str) -> Option<(bool, String)> {
    let s = clean(line);
    META.captures(&s)
        .map(|m| (m[1].eq_ignore_ascii_case("summary"), m[2].trim().into()))
}
fn front(lines: &[&str]) -> usize {
    if lines.first().is_some_and(|s| s.trim_end() == "---") {
        return lines
            .iter()
            .skip(1)
            .position(|s| matches!(s.trim_end(), "---" | "..."))
            .map_or(0, |i| i + 2);
    }
    0
}
pub(super) fn plain(text: &str) -> Vec<&str> {
    let lines: Vec<_> = text.trim_start_matches('\u{feff}').lines().collect();
    let start = front(&lines);
    lines
        .into_iter()
        .skip(start)
        .filter(|l| {
            let s = clean(l);
            !LINE.is_match(&s)
                && !META.is_match(&s)
                && !s.trim().starts_with("End your reply with these ")
                && !s.trim().starts_with("Be concise: lead with the answer")
        })
        .collect()
}
pub(super) fn preview(text: &str) -> String {
    plain(text)
        .into_iter()
        .map(str::trim)
        .find(|s| {
            !s.is_empty()
                && ![
                    "Start your reply by copying the next line",
                    "Begin your reply with this exact line",
                    "(Start your answer with the line above",
                ]
                .iter()
                .any(|p| s.starts_with(p))
        })
        .map_or_else(String::new, |s| truncate(s, 100))
}
pub(super) struct Marker {
    pub id: Option<String>,
    pub cut: bool,
}
pub(super) fn markers(body: &str) -> Result<Marker> {
    static FM: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            &r#"^PREFIX_request\s*:\s+["']?(req_[\w-]+)["']?\s*(?:#.*)?$"#
                .replace("PREFIX", &PREFIX),
        )
        .unwrap()
    });
    static VALID: LazyLock<Regex> = LazyLock::new(|| Regex::new(&format!("(?i)^{ID}$")).unwrap());
    let lines: Vec<_> = body.trim_start_matches('\u{feff}').lines().collect();
    let end = front(&lines);
    let mut fence = None;
    let mut inner = vec![];
    let mut quoted = vec![];
    let mut ids = vec![];
    let mut has_content = false;
    let mut malformed = false;
    for (i, line) in lines.iter().enumerate() {
        let s = line.trim_start_matches(' ');
        if i < end {
            if let Some(m) = FM.captures(line) {
                if VALID.is_match(&m[1]) {
                    ids.push((m[1].to_lowercase(), "start".to_string()))
                } else {
                    malformed = true
                }
            }
        } else {
            if line.len() - s.len() <= 3
                && let Some(c @ ('~' | '`')) = s.chars().next()
            {
                let len = s.chars().take_while(|x| *x == c).count();
                if let Some((ch, n)) = fence {
                    if ch == c && len >= n && len == s.trim_end().len() {
                        if inner.len() == 1 {
                            quoted.push(inner[0])
                        }
                        inner.clear();
                        fence = None;
                        continue;
                    }
                } else if len >= 3 && (c == '~' || !s[len..].contains('`')) {
                    fence = Some((c, len));
                    continue;
                }
            }
            if fence.is_some() {
                if !s.trim().is_empty() {
                    inner.push(*line);
                    if !LINE.is_match(&clean(line)) {
                        has_content = true
                    }
                }
                continue;
            }
        }
        let s = clean(line);
        if let Some(m) = LINE.captures(&s) {
            ids.push((
                m[2].to_lowercase(),
                m.get(1)
                    .map_or(String::new(), |s| s.as_str().to_lowercase()),
            ))
        } else if i >= end && !s.trim().is_empty() && !META.is_match(&s) {
            has_content = true
        }
    }
    if ids.is_empty() {
        for line in quoted {
            if let Some(m) = LINE.captures(&clean(line)) {
                ids.push((
                    m[2].to_lowercase(),
                    m.get(1)
                        .map_or(String::new(), |s| s.as_str().to_lowercase()),
                ))
            }
        }
    }
    if !ids.is_empty() && (malformed || ids.iter().any(|r| r.0 != ids[0].0)) {
        return Err(Error::Conflict("conflicting request markers".into()));
    }
    if !ids.is_empty() && !has_content {
        return Err(Error::Invalid("answer contains only metadata".into()));
    }
    let cut = ids.iter().any(|r| r.1 == "start")
        && !ids.iter().any(|r| r.1 == "end")
        && metadata(body).0.is_none();
    Ok(Marker {
        id: ids.into_iter().next().map(|r| r.0),
        cut,
    })
}
fn words(s: &str) -> Vec<String> {
    plain(s)
        .join("\n")
        .to_lowercase()
        .split(|c: char| !c.is_alphanumeric())
        .filter(|w| !w.is_empty())
        .map(String::from)
        .collect()
}
pub(super) fn echo(text: &str, prompt: &str, known: &str) -> bool {
    if text.trim() == prompt.trim() || text.trim() == known.trim() {
        return true;
    }
    let p = words(prompt);
    let a = words(text);
    if p.is_empty() || a.is_empty() {
        return false;
    }
    let n = p.len().min(2);
    let target: HashSet<_> = p.windows(n).collect();
    let seen: HashSet<_> = a.windows(n).collect();
    if target.intersection(&seen).count() * 5 < target.len() * 4 {
        return false;
    }
    let known: HashSet<_> = words(known).into_iter().chain(p).collect();
    a.into_iter()
        .filter(|w| !known.contains(w))
        .collect::<HashSet<_>>()
        .len()
        <= 10
}
