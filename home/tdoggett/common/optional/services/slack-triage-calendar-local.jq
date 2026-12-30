# Calendar events (from slack-triage-calendar-local.swift) -> the blocks during
# which nothing may be spoken, in the shape the model-based reading returns.
# The same rules as that reading's prompt, as far as rules can go:
#
#   out_of_office     the title starts with a time-off word, or has one and
#                     names the owner ("Sam OOO" is someone else's)
#   interview         the title says so
#   one_on_one        the title says so, or exactly one other person is invited
#   do_not_interrupt  the title matches one of $dni (regular expressions)
#
# Declined and cancelled events are skipped, and so is everything else. An
# all-day event can only be time off.
#
#   jq --arg owner NAME --argjson dni '["regex", ...]' -f this-file
def clean: gsub("\\s+"; " ") | sub("^ "; "") | sub(" $"; "");
def away: "(out of office|ooo|pto|dto|vacation|sick leave|sick day|holiday)";

(.events // []) as $all
| [ $all[]
    | select((.cancelled or .declined) | not)
    | (.title // "" | clean) as $t
    | ( if ($t | test("^" + away + "\\b"; "i"))
           or (($owner | length) > 0
               and ($t | test("\\b" + away + "\\b"; "i"))
               and ($t | ascii_downcase | contains($owner | ascii_downcase)))
        then {kind: "out_of_office", reason: "out of office"}
        elif .all_day then empty
        elif $t | test("\\b(interview|phone screen|hiring panel|candidate|(hiring|onsite) loop)\\b"; "i")
        then {kind: "interview", reason: "interview"}
        elif ($t | test("\\b1 ?[:-] ?1\\b|\\b1 ?on ?1\\b|\\bone[- ]on[- ]one\\b|\\bskip[- ]level\\b|^\\S+( / | ?<> ?)\\S+$"; "i"))
             or .others == 1
        then {kind: "one_on_one",
              reason: (if $t | test("1 ?[:-] ?1"; "i") then $t[0:60] else "1:1 " + $t[0:56] end)}
        elif any($dni[]; . as $re | $t | test($re; "i"))
        then {kind: "do_not_interrupt", reason: $t[0:60]}
        else empty end )
      + {start: .start, "end": .end} ] as $blocks
| {structured_output: {calendar_read: true, events_seen: ($all | length), blocks: $blocks}}
