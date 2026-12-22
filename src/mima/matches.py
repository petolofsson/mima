"""Supplemental active decision pointers. These never reorder the ranked page."""

import re
import sqlite3
from contextlib import closing
from typing import Any, Callable, Iterable

from mima.query import (
    STOPWORDS, SUBJECT_MAX_WORDS, _content_words, _decision_context, _filters, _scope_label,
    build_match_query, query_terms, subject,
)
from mima.util import truncate


def decision_matches(
    conn: sqlite3.Connection, query: str | None, items: list[dict[str, Any]], *,
    project: str | None, scope: str | None, types: Iterable[str], tags: Iterable[str], limit: int,
    semantic: Iterable[tuple[str, float]] = (),
    displaced: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Supplement ranked hits with active decisions matching fields, linked records or topics."""
    if types and "decision" not in types:
        return []
    text = (query or "").strip()
    where, params = _filters(project, scope, ("decision",), tags, False)
    seen = {item["id"] for item in items}
    cap = min(limit, 3)

    def test_matches(name: str, budget: int) -> list[dict[str, Any]]:
        words = _content_words(name[5:].replace("_", " "))
        if not 3 <= len(set(words) - STOPWORDS) <= 20:
            return []
        hits, _ = _field_matches(conn, words, seen, where, params, budget)
        if len(hits) < budget:
            seen.update(hit["id"] for hit in hits)
            # SQLite lower() folds ASCII only. Check the original spelling in Python.
            anchor = name.lower() if name.isascii() else "test_"
            hits.extend(_verification_matches(
                conn, anchor, lambda note: name in re.findall(r"\w+", note),
                seen, where, params, budget - len(hits),
            ))
        return hits

    if text.startswith("test_") and text.isidentifier() and all(
        item.get("matched") == "semantic" for item in items
    ):
        return test_matches(text, cap)

    out = _query_matches(conn, text, seen, where, params, cap, len(items) >= limit, semantic, displaced)
    # A pytest path can match on the filename alone. Preserve the path results first.
    if ".py::test_" in text and len(out) < cap:
        node = re.fullmatch(r"[\w./-]+\.py::(test_\w+)", text)
        if node and node[1].isidentifier() and not any(i.get("matched") == "all words" for i in items):
            seen.update(hit["id"] for hit in out)
            out.extend(test_matches(node[1], cap - len(out)))
    return out


def _query_matches(conn: sqlite3.Connection, query: str, seen: set[str], where: list[str],
                   params: list[Any], cap: int, full: bool, semantic: Iterable[tuple[str, float]],
                   displaced: Iterable[str]) -> list[dict[str, Any]]:
    words = _content_words(query)
    if not words:
        return []
    terms = list(dict.fromkeys(words))
    out = []
    phrase_count = 0
    if full:
        out, phrase_count = _field_matches(conn, words, seen, where, params, cap)
    # Literal search keeps stopwords when there is nothing else to match.
    # Those words alone cannot establish a topic or an evidence link.
    if STOPWORDS.issuperset(terms):
        return out
    if len(out) == cap and (cap - phrase_count < 2 or not 6 <= len(words) <= 20):
        return out
    seen.update(hit["id"] for hit in out)
    if len(terms) < 3:
        return out + _change_matches(conn, query, seen, where, params, cap - len(out))
    links, covered, sources = _linked_matches(conn, words, terms, seen, where, params, cap)
    if not full:
        if links or covered:
            return links
        return _excerpt_matches(conn, words, terms, seen, where, params, cap)
    # A pair of complementary links can displace scattered words but not a
    # whole phrase. Keep the field pointer for a decision matching both.
    promote = len(sources) == 2 and cap - phrase_count >= 2
    if promote and len(out) + len(links) > cap:
        out[phrase_count:] = sorted(out[phrase_count:], key=lambda h: h["id"] not in sources)
        del out[cap - len(links):]
    budget = cap - len(out)
    if budget and not links and not covered:
        links = _excerpt_matches(conn, words, terms, seen, where, params, budget)
        covered = bool(links)
    defer = not promote and not covered and len(terms) < 6 and (budget < 2 or not sources)
    if not defer:
        out.extend(links[:budget])
        seen.update(hit["id"] for hit in links)
    if len(out) < cap and 3 <= len(terms) <= 10:
        out.extend(_related_titles(conn, words, seen, where, params, cap - len(out),
                                   semantic if not out else (), displaced, covered))
    elif len(out) < cap and 10 < len(terms) <= 20:
        if displaced:
            out.extend(_named_subject(conn, query, displaced, seen, where, params))
        if not out and not covered and semantic and len(words) <= 20:
            out.extend(_title_runner_up(conn, words, semantic, seen, where, params))
    if links and defer and len(out) < cap:
        used = {hit["id"] for hit in out}
        out.extend([hit for hit in links if hit["id"] not in used][:cap - len(out)])
    return out


def _decision_match(row: sqlite3.Row, field: str, **details: str) -> dict[str, Any]:
    """Use the same bounded choice and provenance for every decision suggestion."""
    return {"id": row["item_key"], "choice": truncate(row["title"], 180), "matched_field": field,
            **details, "scope": _scope_label(row), "trust": row["trust"]}


def _change_matches(conn: sqlite3.Connection, query: str, seen: set[str], where: list[str],
                    params: list[Any], budget: int) -> list[dict[str, Any]]:
    """Follow a standalone commit ID or an unambiguous abbreviation recorded in scope."""
    if not re.fullmatch(r"[a-fA-F0-9]{7,64}", query):
        return []
    # Check ambiguity before hiding superseded or untagged implementations.
    refs = conn.execute(f"""
        SELECT DISTINCT lower(m.change_ref) FROM implementations m JOIN decisions d ON d.id=m.decision_id
        WHERE lower(m.change_ref) GLOB ? AND lower(m.change_ref) NOT GLOB '*[^a-f0-9]*'
          AND length(m.change_ref) <= 64
          AND d.project_slug IN (SELECT i.project_slug FROM search_items i WHERE {" AND ".join(where)})
        LIMIT 2
    """, [query.lower() + "*", *params]).fetchall()
    if len(refs) != 1:
        return []
    rows = conn.execute(f"""
        SELECT i.item_key, i.title, i.scope, i.project_slug, i.trust, m.id
        FROM implementations m JOIN search_items i ON i.item_key=m.decision_id
        WHERE lower(m.change_ref)=? AND {" AND ".join(where)}
        ORDER BY i.date DESC, i.item_key, m.created_at DESC, m.id
    """, [refs[0][0], *params])
    out = []
    for row in rows:
        key = row["item_key"]
        if key not in seen:
            out.append(_decision_match(row, "implementation", matched_id=row["id"]))
            seen.add(key)
            if len(out) == budget:
                break
    return out


def _linked_matches(conn: sqlite3.Connection, words: list[str], terms: list[str], seen: set[str],
                    where: list[str], params: list[Any], budget: int) -> tuple[list[dict[str, Any]], bool, set[str]]:
    """Return links, full coverage by one link and sources of complementary phrases."""
    match = build_match_query(" ".join(terms), "AND")
    # Keep repeated words in place so deduplication cannot invent a phrase.
    phrases = set()
    if 6 <= len(words) <= 20:
        phrases = {part for part in zip(words, words[1:], words[2:]) if len(set(part)) == 3}
    if phrases:
        whole = " " + " ".join(words) + " "
        # FTS narrows the rows. Check adjacency after stopword removal below.
        match = " OR ".join(f'("{a}" AND "{b}" AND "{c}")' for a, b, c in sorted(phrases))
    # SQLite lower() is ASCII-only. The Python check below handles Unicode.
    anchor = "" if phrases else max((word for word in terms if word.isascii()), default="", key=len)
    # The digest index also contains titles, summaries and uncertainties.
    # Require the words together in one finding, never across fields or reports.
    rows = conn.execute(f"""
        WITH eligible AS (
            SELECT i.item_key, i.title, i.scope, i.project_slug, i.trust, i.date
            FROM search_items i WHERE {" AND ".join(where)}
        ), links AS (
            SELECT e.decision_id, r.id AS ref, 'finding' AS field, f.value AS body
            FROM search_fts JOIN search_items a ON a.rowid=search_fts.rowid
            JOIN reports r ON r.id=a.item_key JOIN decision_evidence e ON e.report_id=r.id
            JOIN json_each(r.digest_json, '$.findings') f
            WHERE search_fts MATCH ? AND a.item_type='finding' AND r.review_state='reviewed'
            UNION ALL
            SELECT decision_id, id, 'implementation', notes FROM implementations
            WHERE decision_id IN (SELECT item_key FROM eligible)
              AND notes IS NOT NULL AND (?='' OR instr(lower(notes), ?) > 0)
        )
        SELECT i.item_key, i.title, i.scope, i.project_slug, i.trust, l.field, l.ref, l.body
        FROM links l JOIN eligible i ON i.item_key=l.decision_id
        ORDER BY i.date DESC, i.item_key, l.field, l.ref
    """, [*params, match, anchor, anchor])
    required = set(terms)
    out = []
    partial = {}
    matched_terms = set()
    sources = set()
    covered = False
    for row in rows:
        key = row["item_key"]
        body = _content_words(row["body"])
        exact = required.issubset(body)
        covered |= exact
        if exact and phrases and whole in " " + " ".join(body) + " ":
            phrases.clear()
            partial.clear()
        if not exact:
            if not phrases:
                continue
            matches = phrases.intersection(zip(body, body[1:], body[2:]))
            if not matches:
                continue
            matched_terms.update(*matches)
            sources.add(key)
        if key in seen:
            continue
        hit = _decision_match(row, row["field"], matched_id=row["ref"])
        if not exact:
            partial.setdefault(key, dict(hit, matched="some words"))
            continue
        out.append(hit)
        seen.add(key)
        if len(out) == budget:
            break
    # One uninterrupted passage wins. Otherwise only promote partial
    # matches that jointly cover the query and fit in the budget.
    if matched_terms != required:
        sources.clear()
    if covered:
        if len(sources) == 2 and budget >= 2:
            extra = [hit for k, hit in partial.items() if k not in seen]
            if len(out) + len(extra) <= budget:
                out.extend(extra)
        return out, True, set()
    return list(partial.values())[:budget], False, sources


def _excerpt_matches(conn: sqlite3.Connection, words: list[str], terms: list[str], seen: set[str],
                     where: list[str], params: list[Any], budget: int) -> list[dict[str, Any]]:
    """Match one cited request or, failing that, a recorded verification note."""
    if len(terms) < 5:
        return []
    anchor = max((word for word in terms if word.isascii()), default="", key=len)
    rows = conn.execute(f"""
        SELECT id, prompt_text FROM requests
        WHERE project_slug IN (SELECT i.project_slug FROM search_items i WHERE {" AND ".join(where)})
          AND instr(lower(prompt_text), ?) > 0
    """, [*params, anchor])
    phrase = " " + " ".join(words) + " "
    source = None
    for row in rows:
        lines = (line for line in row["prompt_text"].splitlines() if anchor in line.lower())
        if any(phrase in " " + " ".join(_content_words(line)) + " " for line in lines):
            if source:
                return []
            source = row["id"]
    if not source:
        return _verification_matches(
            conn, anchor, lambda note: phrase in " " + " ".join(_content_words(note)) + " ",
            seen, where, params, budget,
        )
    rows = conn.execute(f"""
        SELECT DISTINCT i.item_key, i.title, i.scope, i.project_slug, i.trust
        FROM requests q JOIN reports r ON r.request_id=q.id
        JOIN decision_evidence e ON e.report_id=r.id JOIN search_items i ON i.item_key=e.decision_id
        WHERE q.id=? AND r.review_state='reviewed' AND q.project_slug=r.project_slug
          AND i.project_slug=q.project_slug AND {" AND ".join(where)}
        ORDER BY i.date DESC, i.item_key
    """, [source, *params])
    hits = [_decision_match(row, "request", matched_id=source)
            for row in rows if row["item_key"] not in seen]
    # Never choose arbitrarily among sibling decisions when space is tight.
    return hits if len(hits) <= budget else []


def _verification_matches(conn: sqlite3.Connection, anchor: str, matches: Callable[[str], bool],
                          seen: set[str], where: list[str], params: list[Any],
                          budget: int) -> list[dict[str, Any]]:
    """Only point to a check if its note matches and all unseen decisions fit."""
    # Keep SQLite from scanning notes on unrelated projects before applying scope.
    rows = conn.execute(f"""
        SELECT i.item_key, i.title, i.scope, i.project_slug, i.trust, v.id, v.notes
        FROM search_items i CROSS JOIN implementations m ON m.decision_id=i.item_key
        CROSS JOIN verifications v ON v.implementation_id=m.id
        WHERE instr(lower(v.notes), ?) > 0 AND {" AND ".join(where)}
        ORDER BY i.date DESC, i.item_key, v.verified_at DESC, v.rowid DESC
    """, [anchor, *params])
    hits = {}
    for row in rows:
        key = row["item_key"]
        if key in seen or key in hits:
            continue
        if not matches(row["notes"]):
            continue
        hits[key] = _decision_match(row, "verification", matched_id=row["id"])
        if len(hits) > budget:
            return []
    return list(hits.values())


def _semantic_matches(conn: sqlite3.Connection, terms: list[str], semantic: Iterable[tuple[str, float]],
                      seen: set[str], where: list[str], params: list[Any], budget: int,
                      shared_word: bool, counts: dict[str, int]) -> list[dict[str, Any]]:
    """Prefer the strongest unseen alternative. Require word overlap for weaker candidates."""
    out = []
    leaders = list(semantic)
    if not leaders:
        return []
    best = leaders[0][1]
    cap = min(budget, 2)

    def has_word(row: sqlite3.Row) -> bool:
        return conn.execute(
            "SELECT 1 FROM search_fts WHERE rowid=? AND search_fts MATCH ?",
            (row["rowid"], build_match_query(" ".join(terms))),
        ).fetchone() is not None

    allow_second = False
    for rank, (key, score) in enumerate(leaders, 1):
        if key in seen:
            continue
        row = conn.execute(f"""
            SELECT i.rowid, i.item_key, i.title, i.scope, i.project_slug, i.trust FROM search_items i
            WHERE i.item_key=? AND {" AND ".join(where)}
        """, [key, *params]).fetchone()
        if not row:
            continue
        if rank == 1 and cap > 1 and len(leaders) > 1:
            # When ranked titles only share a single word, that word is
            # poor evidence for skipping a close semantic runner-up.
            tied = shared_word and leaders[1][1] >= best * 0.95
            allow_second = tied or has_word(row)
        elif rank == 2 and allow_second:
            # When a visible title matches two terms, the runner-up
            # needs support of its own. Don't backfill a rejected guess.
            if key not in counts and any(counts.get(k, 0) >= 2 for k in seen) and not has_word(row):
                break
        elif rank > 1:
            # Use the same tokenizer and stemming as ranked hits, including
            # compound identifiers. A near tie needs one corroborating term.
            needed = 1 if rank <= 3 and score >= best * 0.95 else 2
            for term in terms:
                if conn.execute("SELECT 1 FROM search_fts WHERE rowid=? AND search_fts MATCH ?",
                                (row["rowid"], f'"{term}"')).fetchone():
                    needed -= 1
                    if not needed:
                        break
            if needed:
                continue
        out.append(_decision_match(row, "decision", matched="semantic"))
        if len(out) == cap:
            break
    return out


def _title_topics(terms: list[str], groups: list[set[str]], titles: dict[str, sqlite3.Row],
                  counts: dict[str, int]) -> tuple[list[set[str]], set[str]]:
    """Collect small groups of choices sharing a phrase in the query or title."""
    topics = []
    subjects = set()
    for start in range(len(groups) - 2):
        keys = set.intersection(*groups[start:start + 3])
        if 0 < len(keys) <= 5:
            topics.append(keys)

    # The user may interleave topics. Consecutive words in a title still
    # count, with leading phrases eligible for multiple active choices.
    phrases: dict[tuple[str, ...], set[str]] = {}
    pairs: dict[tuple[str, str], set[str]] = {}
    query_pairs = set(zip(terms, terms[1:]))
    for key, count in counts.items():
        if count < 2:
            continue
        words = query_terms(titles[key]["title"])
        for i in range(len(words) - 2):
            phrase = tuple(words[i:i + 3])
            if all(word in terms for word in phrase):
                if i == 0:
                    subjects.add(key)
                phrases.setdefault(phrase, set()).add(key)
        for pair in zip(words, words[1:]):
            if pair in query_pairs:
                pairs.setdefault(pair, set()).add(key)
    strong = [keys for keys in phrases.values() if len(keys) <= 5]
    topics.extend(strong)

    # Shorter phrases count only when there are two independent topics.
    # An overlapping word alone cannot manufacture a second obligation.
    if not strong:
        for pair, keys in pairs.items():
            if len(keys) <= 3 and any(set(other).isdisjoint(pair) and keys.isdisjoint(others)
                                      for other, others in pairs.items()):
                topics.append(keys)
                subjects.update(keys)
    return topics, subjects


def _title_runner_up(conn: sqlite3.Connection, words: list[str], semantic: Iterable[tuple[str, float]],
                     seen: set[str], where: list[str], params: list[Any]) -> list[dict[str, Any]]:
    """A long question can bury a short title phrase below the keyword cutoff."""
    leaders = list(semantic)
    if len(leaders) < 2:
        return []
    (first, best), (second, score) = leaders[:2]
    if first not in seen or second in seen or score < best * 0.95:
        return []
    pairs = " OR ".join(f'"{a} {b}"' for a, b in zip(words, words[1:]) if a != b)
    row = conn.execute(f"""
        SELECT i.item_key, i.title, i.scope, i.project_slug, i.trust
        FROM search_items i JOIN search_fts ON search_fts.rowid=i.rowid
        WHERE i.item_key=? AND search_fts MATCH ? AND {" AND ".join(where)}
    """, [second, f"title : ({pairs})", *params]).fetchone()
    return [_decision_match(row, "choice", matched="some words")] if row else []


def _named_subject(conn: sqlite3.Connection, query: str, displaced: Iterable[str], seen: set[str],
                   where: list[str], params: list[Any]) -> list[dict[str, Any]]:
    """Long queries can name several subjects. Recover one displaced keyword hit by name."""
    words = _content_words(query)
    candidates = [key for key in displaced if key not in seen]
    if not candidates:
        return []
    ids = [*seen, *candidates]
    rows = conn.execute(f"""
        SELECT i.item_key, i.title, i.scope, i.project_slug, i.trust FROM search_items i
        WHERE i.item_key IN ({','.join('?' * len(ids))}) AND {" AND ".join(where)}
    """, [*ids, *params])
    named = {}
    for row in rows:
        name = _content_words(subject(row["title"]) or "")
        if len(set(name)) >= 2 and any(words[i:i + len(name)] == name for i in range(len(words))):
            named[row["item_key"]] = (row, name)
    for key in candidates:
        if key not in named:
            continue
        row, name = named[key]
        if any(named[k][1] != name for k in seen.intersection(named)):
            return [_decision_match(row, "decision", matched="some words")]
    return []


def _displaced_match(conn: sqlite3.Connection, displaced: Iterable[str], seen: set[str],
                     terms: list[str], groups: list[set[str]]) -> str | None:
    """Recover a keyword hit for a tag absent from the visible results."""
    # The title groups already enforce scope, tags and active status.
    for key in displaced:
        if key in seen:
            continue
        for word, keys in zip(terms, groups):
            if key not in keys:
                continue
            ids = [key, *seen]
            tagged = conn.execute(f"""
                SELECT i.item_key FROM search_fts JOIN search_items i ON i.rowid=search_fts.rowid
                WHERE search_fts MATCH ? AND i.item_key IN ({','.join('?' * len(ids))})
            """, [f'tags : "{word}"', *ids])
            if {r[0] for r in tagged} != {key}:
                continue
            # A title and its derived tag are the same evidence.
            rest = build_match_query(" ".join(t for t in terms if t != word))
            if conn.execute("""SELECT 1 FROM search_fts JOIN search_items i ON i.rowid=search_fts.rowid
                               WHERE i.item_key=? AND search_fts MATCH ?""", (key, rest)).fetchone():
                return key
    return None


def _related_titles(conn: sqlite3.Connection, words: list[str], seen: set[str],
                    where: list[str], params: list[Any], budget: int,
                    semantic: Iterable[tuple[str, float]], displaced: Iterable[str],
                    covered: bool) -> list[dict[str, Any]]:
    """Cover a missing topic first, then expose alternatives for ambiguous phrases."""
    terms = list(dict.fromkeys(words))
    groups = []
    titles = {}
    counts: dict[str, int] = {}
    for word in terms:
        keys = set()
        for row in conn.execute(f"""
            SELECT i.item_key, i.title, i.scope, i.project_slug, i.trust
            FROM search_fts JOIN search_items i ON i.rowid=search_fts.rowid
            WHERE search_fts MATCH ? AND {" AND ".join(where)}
        """, [f'title : "{word}"', *params]):
            key = row["item_key"]
            keys.add(key)
            titles[key] = row
            counts[key] = counts.get(key, 0) + 1
        groups.append(keys)

    topics, subjects = _title_topics(terms, groups, titles, counts)
    # Check for exactly two complete subject names before inferring
    # another topic. Keep repeated words when testing possible splits.
    if 4 <= len(words) <= 2 * SUBJECT_MAX_WORDS:
        names: dict[tuple[str, ...], set[str]] = {}
        for key, count in counts.items():
            if count >= 2 and (name := subject(titles[key]["title"])):
                parts = tuple(_content_words(name))
                if len(set(parts)) >= 2:
                    names.setdefault(parts, set()).add(key)
        seq = tuple(words)
        splits = [(names[seq[:i]], names[seq[i:]]) for i in range(2, len(seq) - 1)
                  if seq[:i] in names and seq[i:] in names]
        if seq not in names and len(splits) == 1:
            left, right = splits[0]
            pair = left | right
            if len(left) == len(right) == 1 and len(pair) == 2 and len(pair - seen) <= budget:
                topics.extend((left, right))
                # Keep the semantic shortlist if another title on it
                # matches two terms and could connect both subjects.
                semantic = list(semantic)
                if not any(k not in seen and k not in pair and counts.get(k, 0) >= 2 for k, _ in semantic):
                    semantic = ()

    # For fully covered queries avoid redundant alternatives.
    if any(counts.get(key) == len(terms) for key in seen):
        topics = [keys for keys in topics if not seen.intersection(keys)]
    rare = [keys for keys in groups if 0 < len(keys) <= 3 and not seen.intersection(keys)]
    candidates = {key for key in set().union(*topics, *rare) - seen if counts[key] >= 2}
    out = []
    # Prefer new combinations, then rare uncovered words. Keep alternatives
    # for ambiguous leading phrases even when their topic is already visible.
    while candidates and len(out) < budget:
        fresh = [group for group in topics if group.isdisjoint(seen)]
        distinct = [group for group in rare if group.isdisjoint(seen)]
        candidates.intersection_update(subjects.union(*fresh, *distinct))
        if not candidates:
            break

        def score(key):
            coverage = sum(1 / len(g) for g in fresh if key in g)
            rarity = sum(1 / len(g) for g in distinct if key in g)
            overlap = sum(key in g for g in topics)
            return (-coverage, -rarity, -overlap, -counts[key], key)

        key = min(candidates, key=score)
        candidates.remove(key)
        seen.add(key)
        out.append(_decision_match(titles[key], "choice", matched="some words"))
    if displaced and len(out) < budget:
        key = _displaced_match(conn, displaced, seen, terms, groups)
        if key:
            seen.add(key)
            out.append(_decision_match(titles[key], "decision", matched="some words"))
    if semantic and len(out) < budget:
        strong = {key for key in seen if counts.get(key, 0) >= 3}
        if strong:
            # A strong title normally suffices. For a second topic, allow
            # only a close runner-up whose title overlaps the strong topic
            # and whose indexed text matches a different word of the leader.
            semantic = list(semantic)[:2]
            if len(semantic) < 2:
                return out
            (leader, best), (other, score) = semantic
            if leader not in seen or score < best * 0.95:
                return out
            if not any(other in keys and strong.intersection(keys) for keys in groups):
                return out
            terms = [term for term, keys in zip(terms, groups)
                     if leader in keys and keys.isdisjoint(strong)]
            if not terms:
                return out
        overlap = [keys & seen for keys in groups if not keys.isdisjoint(seen)]
        shared_word = len(overlap) == 1 and len(overlap[0]) > 1
        guesses = _semantic_matches(conn, terms, semantic, seen, where, params, budget - len(out),
                                    shared_word, counts)
        # A complete evidence link already covers the query.
        # Keep semantic alternatives only for specific title matches.
        out.extend(hit for hit in guesses if not covered or counts.get(hit["id"], 0) >= 2)
    return out


def _field_matches(conn: sqlite3.Connection, words: list[str], exclude: set[str], where: list[str],
                   params: list[Any], cap: int) -> tuple[list[dict[str, Any]], int]:
    match = build_match_query(" ".join(words), "AND")
    rows = conn.execute(f"""
        SELECT d.id AS item_key, d.choice AS title, d.rationale, d.rules_out, i.scope, i.project_slug, i.trust
        FROM search_fts JOIN search_items i ON i.rowid=search_fts.rowid
        JOIN decisions d ON d.id=i.item_key
        WHERE search_fts MATCH ? AND d.status='active' AND {" AND ".join(where)}
    """, [match, *params])
    candidates = {row["item_key"]: row for row in rows if row["item_key"] not in exclude}
    if not candidates:
        return [], 0
    seen: set[str] = set()
    out = []
    phrase_count = 0
    # Use the same stemming as ordinary search without changing existing v6 libraries.
    # A row per field prevents words from separate questions combining into a hit.
    def parts():
        for key, row in candidates.items():
            yield key, "choice", row["title"]
            for field in ("rationale", "rules_out"):
                if row[field]:
                    yield key, field, row[field]
            for question in _decision_context(conn, key):
                yield key, "question", question

    with closing(sqlite3.connect(":memory:")) as mem:
        mem.execute("""CREATE VIRTUAL TABLE parts USING fts5(
            id UNINDEXED, field UNINDEXED, body, tokenize='porter unicode61')""")
        mem.executemany("INSERT INTO parts VALUES (?, ?, ?)", parts())
        # Exact wording beats scattered mentions when multiple decisions
        # address the same terms. Keep the same tokenizer and field boundary.
        # A phrase needs the original order, including repeated words.
        sequence = " ".join(words)
        phrase = f'"{sequence}"'
        needle = f" {sequence} "

        def content_phrase(body: str) -> bool:
            return len(words) >= 3 and needle in " " + " ".join(_content_words(body)) + " "

        mem.create_function("content_phrase", 1, content_phrase)
        for key, field, exact, consecutive in mem.execute(
            """SELECT id, field, rowid IN (SELECT rowid FROM parts WHERE parts MATCH ?) AS exact,
                      content_phrase(body) AS consecutive FROM parts WHERE parts MATCH ?
               ORDER BY exact DESC, consecutive DESC, bm25(parts), id, field""", (phrase, match)
        ):
            if key in seen:
                continue
            phrase_count += bool(exact or consecutive)
            out.append(_decision_match(candidates[key], field))
            seen.add(key)
            if len(out) == cap:
                break
    return out, phrase_count
