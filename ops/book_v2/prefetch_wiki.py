# Prefetch Wikipedia context for the books in the given batch CSVs into data/enrichment/wikipedia (skips cached ones).
# Usage: python -m ops.book_v2.prefetch_wiki batch1.csv [batch2.csv ...]; book v2 input_builder reads this cache.
import csv
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

from enrichment.context.exploration.auto_wiki import ensure_context
from paths import DATA_DIR

CACHE = DATA_DIR / "enrichment/wikipedia"
ids = [int(r["content_id"]) for f in sys.argv[1:] for r in csv.DictReader(open(f, encoding="utf-8-sig"))]
todo = [i for i in ids if not (CACHE / f"context_{i}.json").exists()]
print(f"{len(ids)} books, {len(todo)} to fetch", flush=True)
st, t0 = Counter(), time.time()


def one(cid):
    try:
        return ensure_context(cid, CACHE)["status"]
    except Exception as e:
        return f"error:{type(e).__name__}"


with ThreadPoolExecutor(3) as ex:
    futs = {ex.submit(one, c): c for c in todo}
    for n, f in enumerate(as_completed(futs), 1):
        st[f.result()] += 1
        if n % 25 == 0 or n == len(todo):
            print(f"{time.strftime('%H:%M')} {n}/{len(todo)} {dict(st)} {(time.time() - t0) / n:.1f}s/book", flush=True)
