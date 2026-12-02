"""One deterministic, independently invocable shard. Columns: value, status."""

import sys
import time

shard = int(sys.argv[1])
time.sleep(0.06)
for i in range(80):
    print(shard * 80 + i, "FAIL" if i % 13 == 0 else "ok", "sample", "abcdefghij" * 5)
