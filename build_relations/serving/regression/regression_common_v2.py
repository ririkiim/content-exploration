import json
import hashlib
from decimal import Decimal, ROUND_HALF_EVEN

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()

def normalize(v, scores, key=None):
    if isinstance(v, dict):
        return {k: normalize(x, scores, k) for k, x in v.items()}
    if isinstance(v, list):
        return [normalize(x, scores, key) for x in v]
    if isinstance(v, (Decimal, int)) and not isinstance(v, bool):
        if key in scores:
            return Decimal(v).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_EVEN)
    return v

def encode(v):
    if isinstance(v, Decimal):
        return "0" if v == 0 else format(v.normalize(), "f")
    if isinstance(v, dict):
        return "{" + ",".join(
            encode(k)+":"+encode(v[k]) for k in sorted(v)
        ) + "}"
    if isinstance(v, list):
        return "[" + ",".join(map(encode,v)) + "]"
    return json.dumps(v, ensure_ascii=False,
                      separators=(",",":"), allow_nan=False)

def project(row, columns, scores):
    missing = set(columns) - set(row)
    require(not missing, f"Missing columns: {missing}")
    return normalize({k:row[k] for k in columns}, scores)

def ordered_rows(rows, pk):
    previous = None
    for row in rows:
        key = row.get(pk)
        require(key is not None, f"NULL key: {pk}")
        require(previous is None or previous < key,
                f"Duplicate or unordered key: {key}")
        previous = key
        yield key, row

def merge(old_rows, new_rows):
    old = next(old_rows, None)
    new = next(new_rows, None)
    while old is not None or new is not None:
        if new is None or (old is not None and old[0] < new[0]):
            yield "REMOVED", old[0], old[1], None
            old = next(old_rows, None)
        elif old is None or new[0] < old[0]:
            yield "ADDED", new[0], None, new[1]
            new = next(new_rows, None)
        else:
            yield "MATCHED", old[0], old[1], new[1]
            old = next(old_rows, None)
            new = next(new_rows, None)
