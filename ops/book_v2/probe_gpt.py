# Send a tiny request through the GPT OAuth bridge; exit 0 if the rate limit has cleared, 1 otherwise.
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from enrichment.llm import oauth_transport as t

d = Path(tempfile.mkdtemp())
(d / "req.json").write_text(json.dumps({"model": "gpt-6-sol", "messages": [
    {"role": "system", "content": "답만"}, {"role": "user", "content": "1+1?"}]}))
env = dict(os.environ, OAUTH_REQUEST_PATH=str(d / "req.json"), OAUTH_OUTPUT_DIR=str(d / "out"))
p = subprocess.run([str(t.ELECTRON), str(t.BRIDGE)], cwd=t.DEVKIT, env=env, capture_output=True, text=True, timeout=120)
sys.exit(0 if p.returncode == 0 else 1)
