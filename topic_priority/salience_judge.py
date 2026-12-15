# Movie/TV topic salience LLM pass: one call per work returns salience, rank and 1-3 core topics.

import argparse
import hashlib
import json
import random
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pandas as pd

from paths import TOPIC_PRIORITY_DIR as H
from topic_priority import build_features as bf

RUNS = H / "runs"
SEED = 20261213
MODEL = "gpt-6-sol"
PROMPT_VERSION = "mt-salience-v1"
SAL = {"central", "major", "minor"}
TYPES = {"THEME", "MOTIF", "EVENT", "SETTING", "META"}

SYSTEM = """당신은 영화·드라마 추천 서비스의 주제 데이터를 정리하는 편집자입니다.
작품 정보와, 이미 추출되어 있는 주제 목록이 주어집니다. 주제를 새로 만들거나 이름·설명을 고치지 말고, 주어진 주제마다 아래 항목만 판정하세요.
작품 정보에 근거해 판단하고, 근거가 약하면 비중을 낮게 매기세요.

- rank: 이 작품을 소개할 때 비중이 큰 순서 (1 = 가장 핵심). 모든 주제에 1부터 n까지 겹치지 않게.
- salience: central(작품의 중심 주제) / major(중요한 갈래) / minor(일부 장면·부수적 요소).
  central 은 보통 1~3개입니다. 주제가 많아도 central 을 남발하지 마세요.
- type: THEME(추상적 의미·문제의식) / MOTIF(반복·상징적으로 쓰이는 구체 소재나 이미지) / EVENT(줄거리 속 구체 사건) /
        SETTING(시대·장소 배경 자체) / META(작품의 형식·연출·장르 관습. 이야기 속 인물이 무언가를 '연출'하는 것은 META 아님)
- reason: 한 문장 근거.
그리고 작품 전체의 핵심 주제 1~3개를 core 에 topic_id 로 적으세요 (rank 상위와 일치).

JSON 하나만 출력하세요:
{"core": [topic_id, ...], "topics": [{"topic_id": 0, "rank": 1, "salience": "central", "type": "THEME", "reason": "..."}]}"""
USER = "다음 작품의 주어진 주제들에 중요도와 유형을 판정해줘.\n{input_json}"
PROMPT_SHA = hashlib.sha256((PROMPT_VERSION + SYSTEM + USER).encode()).hexdigest()


def load_inputs():
    topics = [t for t in json.loads(bf.DEFAULTS["topics"].read_text()) if t["content_type"] in ("movie", "tv")]
    by = {}
    for t in topics:
        by.setdefault(int(t["content_id"]), []).append(t)
    db = bf.RODB()
    meta = {}
    for cid, ctype, title, year in db.q("c", "SELECT content_id, content_type, title, release_year FROM public.content WHERE content_id = ANY(%s)", (sorted(by),)):
        meta[int(cid)] = {"content_id": int(cid), "media": ctype, "title": title, "year": year}
    for tbl in ("movie_detail", "tv_detail"):
        for cid, ov, gen, kw in db.q("d", f"SELECT content_id, overview, genres, keywords FROM public.{tbl} WHERE content_id = ANY(%s)", (sorted(by),)):
            meta[int(cid)].update({"overview": ov, "genres": gen, "keywords": kw})
    db.close()
    return by, meta


def kw_list(k, n=20):
    if not k:
        return []
    if isinstance(k, str):
        try:
            k = json.loads(k)
        except Exception:
            return [k][:n]
    out = []
    for x in k:
        out.append(x.get("name") if isinstance(x, dict) else str(x))
    return [x for x in out if x][:n]


def payload(m, ts, order_seed=None):
    ts = sorted(ts, key=lambda t: int(t["topic_id"]))
    if order_seed is not None:
        random.Random(order_seed).shuffle(ts)
    gen = m.get("genres")
    if isinstance(gen, list):
        gen = [g.get("name") if isinstance(g, dict) else g for g in gen]
    return {"content_id": m["content_id"], "media": m["media"], "title": m["title"], "year": m.get("year"),
            "genres": gen, "keywords": kw_list(m.get("keywords")), "overview": (m.get("overview") or "").strip(),
            "topics": [{"topic_id": int(t["topic_id"]), "name": t["original_name"], "context": t["context_text"]} for t in ts]}


def sample(by, meta):
    judged = [w["content_id"] for w in json.loads((H / "judge_sample.json").read_text()) if w["type"] != "book"]
    rows = []
    for cid, ts in by.items():
        if cid in judged or cid not in meta or len(ts) < 2:
            continue
        L = len(json.dumps(payload(meta[cid], ts), ensure_ascii=False))
        rows.append({"cid": cid, "media": meta[cid]["media"], "n": len(ts), "len": L})
    D = pd.DataFrame(rows)
    D["nbin"] = pd.cut(D.n, [1, 3, 6, 1000], labels=["2-3", "4-6", "7+"])
    D["lbin"] = D.groupby("media")["len"].transform(lambda s: pd.qcut(s, 3, labels=False))
    rng = np.random.default_rng(SEED)
    cells = list(D.groupby(["media", "nbin", "lbin"], observed=True))
    per = 180 // len(cells); extra = 180 - per * len(cells)
    picks = []
    for i, (_, g) in enumerate(cells):
        k = min(len(g), per + (1 if i < extra else 0))
        picks += [int(x) for x in rng.choice(g.cid.values, size=k, replace=False)]
    if len(picks) < 180:
        rest = D[~D.cid.isin(picks)]
        picks += [int(x) for x in rng.choice(rest.cid.values, size=180 - len(picks), replace=False)]
    return judged, picks


def validate(resp, pl):
    ids = [t["topic_id"] for t in pl["topics"]]
    errs = []
    ts = resp.get("topics") if isinstance(resp, dict) else None
    if not isinstance(ts, list):
        return ["no topics list"]
    got = [t.get("topic_id") for t in ts]
    if sorted(got) != sorted(ids):
        errs.append(f"topic ids mismatch: missing {sorted(set(ids) - set(got))} unknown {sorted(set(got) - set(ids))} dup {len(got) - len(set(got))}")
    for t in ts:
        if t.get("salience") not in SAL:
            errs.append(f"bad salience {t.get('salience')}")
        if t.get("type") not in TYPES:
            errs.append(f"bad type {t.get('type')}")
        if not isinstance(t.get("reason"), str) or not t["reason"].strip():
            errs.append("missing reason")
    if sorted(t.get("rank") for t in ts if isinstance(t.get("rank"), int)) != list(range(1, len(ids) + 1)):
        errs.append("rank not permutation")
    core = resp.get("core")
    if not isinstance(core, list) or not (1 <= len(core) <= 3) or not set(core) <= set(ids):
        errs.append("bad core")
    return errs


def run_one(cid, run, pl):
    from enrichment.llm.oauth_transport import call_oauth
    d = RUNS / str(cid) / f"r{run}"
    if (d / "validation.json").exists():
        return json.loads((d / "validation.json").read_text())
    d.mkdir(parents=True, exist_ok=True)
    req = {"model": MODEL, "messages": [{"role": "system", "content": SYSTEM},
                                        {"role": "user", "content": USER.format(input_json=json.dumps(pl, ensure_ascii=False, indent=1))}]}
    (d / "request.json").write_text(json.dumps(req, ensure_ascii=False, indent=1))
    (d / "input.json").write_text(json.dumps(pl, ensure_ascii=False, indent=1))
    attempts = []
    status, resp = "HOLD", None
    for a in range(2):
        t0 = time.perf_counter()
        try:
            r = call_oauth(d / "request.json", d / f"attempt_{a + 1}", timeout=300)
            txt = r["raw_text"]
            resp = json.loads(txt[txt.index("{"): txt.rindex("}") + 1])
            errs = validate(resp, pl)
        except Exception as e:
            errs = [f"exception: {type(e).__name__}: {str(e)[:200]}"]
            txt = ""
        attempts.append({"attempt": a + 1, "errors": errs, "seconds": round(time.perf_counter() - t0, 1),
                         "prompt_chars": len(req["messages"][0]["content"]) + len(req["messages"][1]["content"]),
                         "response_chars": len(txt)})
        if not errs:
            status = "PASSED"; break
    if status == "PASSED":
        (d / "response.json").write_text(json.dumps(resp, ensure_ascii=False, indent=1))
    v = {"content_id": cid, "run": run, "status": status, "attempts": attempts, "model": MODEL,
         "prompt_version": PROMPT_VERSION, "prompt_sha256": PROMPT_SHA, "order": [t["topic_id"] for t in pl["topics"]]}
    (d / "validation.json").write_text(json.dumps(v, ensure_ascii=False, indent=1))
    return v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=2)
    a = ap.parse_args()
    by, meta = load_inputs()
    if (H / "sample.json").exists():
        smp = json.loads((H / "sample.json").read_text())
    else:
        judged, picks = sample(by, meta)
        smp = {"judged": judged, "stratified": picks}
        (H / "sample.json").write_text(json.dumps(smp))
    jobs = [(c, 1, payload(meta[c], by[c], f"{SEED}-{c}-1")) for c in smp["judged"]] + \
           [(c, 2, payload(meta[c], by[c], f"{SEED}-{c}-2")) for c in smp["judged"]] + \
           [(c, 1, payload(meta[c], by[c])) for c in smp["stratified"]]
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(run_one, c, r, p): (c, r) for c, r, p in jobs}
        for f in as_completed(futs):
            c, r = futs[f]
            try:
                v = f.result()
            except Exception:
                v = {"content_id": c, "run": r, "status": "ERROR", "trace": traceback.format_exc()[-500:]}
            done += 1
            print(time.strftime("%H:%M:%S"), done, len(jobs), c, r, v["status"], flush=True)
    man = {"model": MODEL, "provider": "chatgpt_oauth (도서 v2 와 같은 클라이언트)", "prompt_version": PROMPT_VERSION,
           "prompt_sha256": PROMPT_SHA, "jobs": len(jobs), "wall_seconds": round(time.time() - t0, 1), "workers": a.workers,
           "judged_works": len(smp["judged"]), "stratified_works": len(smp["stratified"])}
    (H / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1))
    print(json.dumps(man, ensure_ascii=False))


if __name__ == "__main__":
    main()
