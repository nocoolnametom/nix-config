# Checks with its own copy of the cases, so editing the test doesn't help.
python3 -B - <<'PY'
import sys
sys.path.insert(0, ".")
from ranges import parse, write
assert parse("1-3,7") == [1, 2, 3, 7]
assert parse("4") == [4]
assert parse("10-12") == [10, 11, 12]
assert write(parse("2-5, 9-10")) == "2-5,9-10"
PY
