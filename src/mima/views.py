"""Compact project and search views shared by CLI and MCP."""

from typing import Any

from mima.query import subject


def overview(status: dict[str, Any]) -> dict[str, Any]:
    """Summarize one project. Keep the original data for unfamiliar states."""
    if not status["scope"].startswith("project:"):
        return status
    alerts: dict[str, dict[str, Any]] = {}

    def flag(kind: str, ref: str) -> None:
        entry = alerts.setdefault(kind, {"count": 0, "example_id": ref})
        entry["count"] += 1

    subjects: set[str] = set()
    active = 0
    for decision in status["decisions"]:
        if decision["status"] == "superseded":
            continue
        if decision["status"] != "active":
            return status
        active += 1
        if name := subject(decision["choice"]):
            subjects.add(name)
        check = decision["verification_status"]
        if check in ("fail", "partial"):
            flag(check, decision["id"])
        elif check not in ("pass", "pending", "not_implemented"):
            return status
    for item in status["aging"]:
        flag("aging_" + item["kind"], item["id"])

    brief = {k: v for k, v in status.items() if k not in ("decisions", "aging", "unreviewed")}
    brief.update(active_decisions=active, alerts=alerts)
    if active and status["next"]["action"] != "check_freshness":
        # Offer vocabulary only when it fits. A partial list would bias discovery.
        if subjects and sum(len(name.encode()) + 3 for name in subjects) <= 640:
            brief["search_terms"] = sorted(subjects)
        brief["lookup_hint"] = (
            "Search several topic words together. Read applicable decisions, replacements and shared "
            "evidence before expanding. Search again for unresolved rules or gaps."
        )
    # An empty work queue can coexist with a failed or partial verification.
    issue = alerts.get("fail") or alerts.get("partial")
    if issue and status["next"]["action"] == "ask":
        brief["next"] = {"action": "read", "id": issue["example_id"],
                         "why": "Review the latest check before relying on this decision."}
    return brief


def previews(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Preserve hit order, evidence pointers, trust and supersession metadata."""
    hits = []
    for rank, hit in enumerate(items):
        item = hit.copy()
        if item["item_type"] in ("active_decision", "superseded_decision"):
            if item.get("choice") and item["choice"] == item.get("title_or_question"):
                del item["title_or_question"]
            if rank and item.get("snippet") and item.get("rationale"):
                del item["rationale"]
                item["read_for_rationale"] = True
        hits.append(item)
    return hits


def choices(items: list[dict[str, Any]], matches: list[dict[str, Any]]) -> dict[str, Any]:
    """Project a decision search after ranking. Keep history out of the active list."""
    def choice(hit):
        return {key: hit[key] for key in ("scope", "id", "choice")}

    active, history = [], []
    for hit in items:
        if hit["item_type"] == "superseded_decision":
            history.append({"id": hit["id"], "replaced_by": hit["replaced_by"]})
            continue
        row = choice(hit)
        snippet = hit["snippet"]
        if len(active) < 3 and snippet.strip("…") not in hit["choice"]:
            row["snippet"] = snippet
        active.append(row)
    result = {"count": len(active), "items": active}
    if matches:
        result["decision_matches"] = [choice(hit) for hit in matches]
    if history:
        result["superseded"] = history
    return result
