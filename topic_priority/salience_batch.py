# Run the movie/TV salience LLM pass in batches with rate-limit gating and resume.

import argparse
import re
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pandas as pd

from topic_priority import salience_judge as P

from paths import TOPIC_PRIORITY_DIR as H
BACKOFF = 15 * 60


LIMIT_RE = re.compile(r"429|usage.?limit|rate.?limit|too many requests|한도", re.I)
CONSEC_PAUSE = 6   # 여러 작업에서 연속 전송 실패가 이만큼이면 한도로 보고 멈춤


class Gate:
    def __init__(self, logdir):
        self.ok = threading.Event(); self.ok.set()
        self.lock = threading.Lock(); self.logdir = logdir; self.paused_since = None
        self.consec = 0; self.fail_works = set(); self.later = []

    def success(self):
        with self.lock:
            self.consec = 0; self.fail_works.clear()

    def failure(self, cid, err):
        """연속 실패 집계. 서로 다른 작업 3개 이상에서 연속 CONSEC_PAUSE 회 실패하면 멈춤 → True."""
        with self.lock:
            self.consec += 1; self.fail_works.add(cid)
            limit = bool(LIMIT_RE.search(err)) or (self.consec >= CONSEC_PAUSE and len(self.fail_works) >= 3)
            if limit and self.ok.is_set():
                self.ok.clear(); self.paused_since = time.time()
                self.log({"event": "PAUSE", "content_id": cid, "error": err, "consecutive_failures": self.consec})
                self.consec = 0; self.fail_works.clear()
                threading.Thread(target=probe_loop, args=(self,), daemon=True).start()
            return limit

    def retry_later(self, cid):
        with self.lock:
            self.later.append(cid)
            self.log({"event": "RETRY_LATER", "content_id": cid})

    def log(self, ev):
        with open(self.logdir / "limit_events.jsonl", "a") as f:
            f.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S"), **ev}, ensure_ascii=False) + "\n")


def call_with_gate(gate, cid, pl):
    """한 작품 처리. 전송 실패면 큐를 멈추고 기다렸다가 같은 작품을 다시 시도."""
    from enrichment.llm.oauth_transport import call_oauth
    d = P.RUNS / str(cid) / "r1"
    if (d / "validation.json").exists():
        return json.loads((d / "validation.json").read_text())
    d.mkdir(parents=True, exist_ok=True)
    req = {"model": P.MODEL, "messages": [{"role": "system", "content": P.SYSTEM},
                                          {"role": "user", "content": P.USER.format(input_json=json.dumps(pl, ensure_ascii=False, indent=1))}]}
    (d / "request.json").write_text(json.dumps(req, ensure_ascii=False, indent=1))
    (d / "input.json").write_text(json.dumps(pl, ensure_ascii=False, indent=1))
    attempts, status, resp, n_val = [], "HOLD", None, 0
    k = 0; transport_fail = 0
    while n_val < 2:
        gate.ok.wait()
        k += 1
        t0 = time.perf_counter()
        try:
            r = call_oauth(d / "request.json", d / f"attempt_{int(time.time() * 1000)}_{k}", timeout=300)
            gate.success()
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:200]}"
            attempts.append({"attempt": k, "transport_error": err, "seconds": round(time.perf_counter() - t0, 1)})
            if gate.failure(cid, err):   # 한도 신호 또는 여러 작업 연속 실패 → 큐 멈춤
                transport_fail = 0
                continue
            transport_fail += 1
            if transport_fail > 3:   # 30/60/120초 재시도 후에도 실패 → 나중에 다시 (HOLD 아님)
                gate.retry_later(cid)
                return {"content_id": cid, "run": 1, "status": "RETRY_LATER", "attempts": attempts}
            time.sleep(30 * 2 ** (transport_fail - 1))
            continue
        txt = r["raw_text"]
        try:
            resp = json.loads(txt[txt.index("{"): txt.rindex("}") + 1]); errs = P.validate(resp, pl)
        except Exception as e:
            errs = [f"parse: {e}"]
        n_val += 1
        attempts.append({"attempt": k, "errors": errs, "seconds": round(time.perf_counter() - t0, 1),
                         "prompt_chars": len(req["messages"][0]["content"]) + len(req["messages"][1]["content"]),
                         "response_chars": len(txt)})
        if not errs:
            status = "PASSED"; break
    if status == "PASSED":
        (d / "response.json").write_text(json.dumps(resp, ensure_ascii=False, indent=1))
    v = {"content_id": cid, "run": 1, "status": status, "attempts": attempts, "model": P.MODEL,
         "prompt_version": P.PROMPT_VERSION, "prompt_sha256": P.PROMPT_SHA, "order": [t["topic_id"] for t in pl["topics"]]}
    (d / "validation.json").write_text(json.dumps(v, ensure_ascii=False, indent=1))
    return v


def probe_loop(gate):
    """멈춘 동안 15분마다 가벼운 시험 호출 (시간당 최대 4회). 성공하면 재개."""
    from enrichment.llm.oauth_transport import call_oauth
    probe_dir = gate.logdir / "probes"; probe_dir.mkdir(exist_ok=True)
    req = probe_dir / "request.json"
    req.write_text(json.dumps({"model": P.MODEL, "messages": [{"role": "system", "content": "JSON 만 출력."},
                                                              {"role": "user", "content": '{"ok": true} 를 그대로 출력해줘.'}]}))
    n = 0
    while not gate.ok.is_set():
        time.sleep(BACKOFF)
        if time.time() - gate.paused_since > 6 * 3600:   # 5시간 창보다 길게 막힘 → 주간 한도 의심: 시험 중단, 사람 확인
            gate.log({"event": "WEEKLY_SUSPECT", "paused_minutes": round((time.time() - gate.paused_since) / 60, 1)})
            return
        n += 1
        try:
            call_oauth(req, probe_dir / f"probe_{int(time.time())}", timeout=120)
            gate.log({"event": "RESUME", "probes": n, "paused_minutes": round((time.time() - gate.paused_since) / 60, 1)})
            gate.ok.set()
        except Exception as e:
            gate.log({"event": "PROBE_FAIL", "probe": n, "error": f"{type(e).__name__}: {str(e)[:200]}"})


def pick(by, meta, n, exclude, seed):
    rows = []
    for cid, ts in by.items():
        if cid in exclude or cid not in meta or len(ts) < 2:
            continue
        rows.append({"cid": cid, "media": meta[cid]["media"], "n": len(ts),
                     "len": len(json.dumps(P.payload(meta[cid], ts), ensure_ascii=False))})
    D = pd.DataFrame(rows)
    D["nbin"] = pd.cut(D.n, [1, 3, 6, 1000], labels=["2-3", "4-6", "7+"])
    D["lbin"] = D.groupby("media")["len"].transform(lambda s: pd.qcut(s, 3, labels=False))
    # 층 비율대로 (모집단 비례)
    rng = np.random.default_rng(seed)
    picks = []
    for _, g in D.groupby(["media", "nbin", "lbin"], observed=True):
        k = int(round(n * len(g) / len(D)))
        picks += [int(x) for x in rng.choice(g.cid.values, size=min(k, len(g)), replace=False)]
    rest = D[~D.cid.isin(picks)]
    if len(picks) < n:
        picks += [int(x) for x in rng.choice(rest.cid.values, size=n - len(picks), replace=False)]
    return sorted(picks[:n])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--n", type=int, default=1000)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--all", action="store_true", help="남은 작품 전부 (토픽 2개 이상)")
    a = ap.parse_args()
    B = H / "batches" / a.name; B.mkdir(parents=True, exist_ok=True)
    by, meta = P.load_inputs()
    if (B / "works.json").exists():
        works = json.loads((B / "works.json").read_text())
    else:
        smp = json.loads((H / "sample.json").read_text())
        done = set(smp["judged"]) | set(smp["stratified"])
        for other in (H / "batches").glob("*/works.json"):
            done |= set(json.loads(other.read_text()))
        if a.all:
            works = sorted(c for c, ts in by.items() if c not in done and c in meta and len(ts) >= 2)
        else:
            works = pick(by, meta, a.n, done, P.SEED + len(list((H / "batches").glob("*/works.json"))))
        (B / "works.json").write_text(json.dumps(works))
    gate = Gate(B)
    t0 = time.time(); n = 0
    with ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(call_with_gate, gate, c, P.payload(meta[c], by[c])): c for c in works}
        for f in as_completed(futs):
            n += 1
            try:
                v = f.result(); st = v["status"]
            except Exception as e:
                st = f"ERROR {e}"
            with open(B / "log.txt", "a") as lf:
                lf.write(f"{time.strftime('%H:%M:%S')} {n}/{len(works)} {futs[f]} {st}\n")
    if gate.later:   # 나중에 다시: 한 번 더 큐에 넣음
        later, gate.later = list(gate.later), []
        with ThreadPoolExecutor(a.workers) as ex:
            futs = {ex.submit(call_with_gate, gate, c, P.payload(meta[c], by[c])): c for c in later}
            for f in as_completed(futs):
                v = f.result()
                with open(B / "log.txt", "a") as lf:
                    lf.write(f"{time.strftime('%H:%M:%S')} retry {futs[f]} {v['status']}\n")
    summ = {"batch": a.name, "retry_later_left": gate.later, "works": len(works), "wall_seconds": round(time.time() - t0, 1), "workers": a.workers,
            "model": P.MODEL, "prompt_version": P.PROMPT_VERSION, "prompt_sha256": P.PROMPT_SHA,
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    (B / "summary.json").write_text(json.dumps(summ, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
