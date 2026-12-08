import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

p = argparse.ArgumentParser()

p.add_argument(
    "--provider", choices=["luna", "oauth"],
    default="luna"
)
p.add_argument("--prepared", required=True)
p.add_argument("--workers", type=int, default=4)
p.add_argument("--max-batches", type=int, default=0)
p.add_argument("--run", action="store_true")
p.add_argument("--recover-only", action="store_true")
p.add_argument("--retry-failed", action="store_true")

a = p.parse_args()

script = HERE / (
    "05b_run_luna.py" if a.provider == "luna"
    else "05_run_review.py"
)

cmd = [
    sys.executable, str(script),
    "--prepared", a.prepared,
    "--max-batches", str(a.max_batches)
]

if a.provider == "luna":
    cmd += ["--workers", str(a.workers)]
else:
    cmd += ["--mode", "all"]

if a.run:
    cmd.append("--run")

if a.recover_only:
    cmd.append("--recover-only")

if a.retry_failed:
    if a.provider != "oauth":
        p.error("--retry-failed is OAuth only")
    cmd.append("--retry-failed")

os.execv(sys.executable, cmd)
