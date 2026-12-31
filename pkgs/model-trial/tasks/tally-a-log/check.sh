python3 -I - <<'PY'
import json, re
want = {}
for line in open("jobs.log"):
    job, status = re.search(r"job=(\w+) status=(\w+)", line).groups()
    want[job] = want.get(job, 0) + 1 if status == "FAILED" else 0
want = {k: v for k, v in want.items() if v}
assert len(want) == 2, want
assert json.load(open("report.json")) == want
PY
