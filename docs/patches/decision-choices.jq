# Local trial for project-scoped decision searches. Read the full record before acting.
def preview:
  ((.snippet // "") | gsub("^…+|…+$"; "")) as $text
  | if (.choice | contains($text)) then {} else {snippet} end;

def short_title:
  .choice | if test("^[^:\n`]{1,60}:\\s+\\S") then split(":")[0]
            elif length > 60 then .[:60] + "…" else . end;

if .ok == true and .trust == "untrusted_evidence" and (.evidence_notice | type == "string")
   and (.items | type == "array") and (.query | type == "string") then
  {trust, evidence_notice, query,
   ranked: ([.items[] | select(.item_type == "active_decision")] | to_entries |
            map(.key as $rank | .value | {scope,id,choice} +
                (if $rank < 3 and $ARGS.named.snippets == true then preview else {} end))),
   suggestions: [.decision_matches[]? | {scope,id,choice}]}
  | if $ARGS.named.titles == true and (.ranked | length) > 10 then
      .more = (.ranked[10:] | group_by(.scope)
        | map({key: .[0].scope, value: map([.id, short_title])}) | from_entries)
      | .ranked = .ranked[:10]
    else . end
else error("expected a successful Mima search") end
