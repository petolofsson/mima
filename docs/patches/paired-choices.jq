# jq -s on two decision-choices.jq results for one ticket.
# A null choice repeats the first search's choice for this ID.
def hits: .ranked[], .suggestions[];
def rows($seen):
  map([.id, (if $seen[.id] == .choice then null else .choice end), (.snippet // empty)]);
def view($seen):
  {query, ranked: (.ranked | rows($seen)), suggestions: (.suggestions | rows($seen))};

.[0].evidence_notice as $notice
| if length != 2 or ($notice | type) != "string" or $notice == "" or
    any(.[]; .trust != "untrusted_evidence" or .evidence_notice != $notice or
        (.query | type) != "string" or (.ranked | type) != "array" or
        (.suggestions | type) != "array" or has("more"))
  then error("expected two full choice lists") else . end
| ([.[] | hits | .scope] | unique) as $scopes
| if ($scopes | length) > 1 or any(.[] | hits;
    (.scope | type) != "string" or (.id | type) != "string" or
    (.choice | type) != "string" or (has("snippet") and (.snippet | type) != "string"))
  then error("expected one scope and complete choices") else . end
| (.[0] | [hits | {key: .id, value: .choice}] | from_entries) as $seen
| if any(.[0] | hits; $seen[.id] != .choice)
  then error("ambiguous first choice") else . end
| {trust: .[0].trust, evidence_notice: $notice, scope: $scopes[0],
   first: (.[0] | view({})), retry: (.[1] | view($seen))}
