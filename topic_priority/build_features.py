# Topic feature table (tf-v1): one row of features per topic, plus shared DB/file helpers for topic priority.

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import statistics
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

from paths import B03_DIR, DATA_DIR, ROOT, TOPIC_PRIORITY_DIR

FEATURE_VERSION = "tf-v1"
CORPUS_STATS_VERSION = "cs-v1"   # 앵커 df/idf 계산식 버전 (corpus_snapshot_id 에 포함)
CODE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
HERE = Path(__file__).resolve().parent
SNAP = "20261211T092258720473Z"
SNAP_DIR = DATA_DIR / "enrichment/enrichment_v2/embeddings/topics" / SNAP
DEFAULTS = {
    "topics": SNAP_DIR / "topics.json",
    "embeddings": SNAP_DIR / "topic_embeddings.npz",
    "serving": SNAP_DIR / "service_topic_candidates_v2/evidence_ranking_v1/serving_policy_v1/serving_candidates.jsonl",
    "toc_hold": SNAP_DIR / "b04_toc_hold_v1.json",
    "b03_file": B03_DIR / "results" / SNAP / "candidates.jsonl",
}
B03_POLICY_ID = 13          # P13 = enrichment.concept_link_policy.policy_id 13 (로컬 DB)
SOURCE_KIND = {"description": "desc", "wikipedia": "wiki", "table_of_contents": "toc"}
SENT_SPLIT = re.compile(r"(?<=[.!?。…])\s+")


# 공통 유틸
def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path, chunk=1 << 22) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for blk in iter(lambda: f.read(chunk), b""):
            h.update(blk)
    return h.hexdigest()


# 열 타입을 명시한다. 재사용 행(parquet 왕복)과 새로 계산한 행이 같은 타입이 되어야
# 내용 해시가 비교 가능하다(멱등성·증분 동등성 시험).
INT_COLS = set("""topic_id content_id release_id n_evidence n_evidence_sources n_evidence_desc n_evidence_wiki
n_evidence_toc n_evidence_sentences n_evidence_invalid n_anchors n_source_keywords b03_accepted_n b03_held_n
b03_rejected_n n_anchor_keyword_match n_anchor_genre_match n_serving_edges n_primary n_expansion
n_quality_gate_passed n_inbound_edges n_topics_in_work min_anchor_df max_anchor_df desc_chars wiki_chars
toc_chars n_input_keywords n_genres n_work_keywords n_work_concepts""".split())
FLOAT_COLS = set("best_ce max_cos_to_sibling centroid_cos median_anchor_df mean_anchor_idf min_anchor_idf".split())
BOOL_COLS = set("""b04_toc_hold single_sentence_evidence toc_only anchor_matches_work_keyword work_genre_match
has_embedding is_hub_anchor extracted_without_keywords kdc_valid has_keywords has_concepts has_genres has_kdc
has_yes24_category""".split())
LIST_COLS = set("evidence_sources anchor_keys anchor_df genres keyword_sources concept_sources".split())


def _pylist(v):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    return [x.item() if hasattr(x, "item") else x for x in list(v)]


def cast(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for c in df.columns:
        if c in INT_COLS:
            df[c] = pd.to_numeric(df[c], errors="raise").astype("Int64")
        elif c in FLOAT_COLS:
            df[c] = pd.to_numeric(df[c], errors="raise").astype("Float64")
        elif c in BOOL_COLS:
            df[c] = df[c].astype("boolean")
        elif c in LIST_COLS:
            df[c] = df[c].map(_pylist).astype(object)
        else:
            df[c] = df[c].astype("string")
    return df


def read_pq(p):
    return cast(pd.read_parquet(p, dtype_backend="numpy_nullable"))


def jhash(obj) -> str:
    return sha256_bytes(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def norm_key(s) -> str:
    """앵커·키워드·장르 대조용 키: NFKC, 소문자, 공백 제거."""
    if s is None:
        return ""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(s)).lower())


def load_dsn(var="DATABASE_URL") -> str:
    if os.environ.get(var, "").strip():
        return os.environ[var].strip()
    env = ROOT / ".env"
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == var:
                return v.strip().strip('"').strip("'")
    sys.exit(f"[error] {var} 없음")


class RODB:
    """로컬 DB 읽기 전용 접속. 쿼리마다 transaction_read_only 를 확인하고 ROLLBACK."""

    def __init__(self, var="DATABASE_URL"):
        import psycopg
        self.conn = psycopg.connect(load_dsn(var), application_name="topic_quality_v1_features_ro")
        self.conn.read_only = True
        self.conn.autocommit = False
        self.query_log = []

    def q(self, name, sql, params=None):
        t0 = time.time()
        with self.conn.cursor() as cur:
            cur.execute("SELECT current_setting('transaction_read_only')")
            if cur.fetchone()[0] != "on":
                raise RuntimeError("READ ONLY 가 아닙니다")
            cur.execute("SET LOCAL statement_timeout = '180s'")
            cur.execute(sql, params)
            rows = cur.fetchall()
        self.conn.rollback()
        self.query_log.append({"name": name, "sql_sha256": sha256_bytes(sql.encode())[:16],
                               "rows": len(rows), "data_sha256": jhash([list(map(str, r)) for r in rows])[:16],
                               "sec": round(time.time() - t0, 2)})
        return rows

    def info(self):
        r = self.q("db_info", "SELECT current_database(), current_user, split_part(version(), ' on ', 1)")
        return dict(zip(["database", "user", "server"], r[0]))

    def close(self):
        self.conn.close()


# 입력 로드
def load_topics(path: Path, exclude: set[int]):
    tps = json.loads(path.read_text())
    return [t for t in tps if int(t["content_id"]) not in exclude]


def anchor_keys(t):
    seen, out = set(), []
    for a in t.get("anchor_concepts") or []:
        k = norm_key(a.get("normalized_name") or a.get("original_name"))
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def load_serving(path: Path):
    """B04 serving_policy_v1 후보 간선을 토픽별 연결 신호로 요약한다(파일 그대로 사용)."""
    out = defaultdict(lambda: {"n_serving_edges": 0, "n_primary": 0, "n_expansion": 0,
                               "n_quality_gate_passed": 0, "best_ce": None, "n_inbound_edges": 0})
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        s = out[int(r["source_topic_id"])]
        s["n_serving_edges"] += 1
        s["n_primary"] += r.get("tier") == "PRIMARY"
        s["n_expansion"] += r.get("proposed_serving_tier") == "EXPANSION"
        s["n_quality_gate_passed"] += bool(r.get("quality_gate_passed"))
        ce = r.get("ce_score")
        if ce is not None and (s["best_ce"] is None or ce > s["best_ce"]):
            s["best_ce"] = float(ce)
        out[int(r["target_topic_id"])]["n_inbound_edges"] += 1
    return out


class Embeddings:
    """npz(압축 zip)는 mmap 이 되지 않는다. context_embeddings 와 topic_ids 를
    cache/emb_<sha16>/ 에 .npy 로 한 번 풀어 두고 mmap_mode='r' 로 읽는다. 새 임베딩은 계산하지 않는다."""

    def __init__(self, npz: Path, npz_sha: str):
        d = TOPIC_PRIORITY_DIR / "cache" / f"emb_{npz_sha[:16]}"
        ctx, ids = d / "context_embeddings.npy", d / "topic_ids.npy"
        if not (ctx.exists() and ids.exists()):
            d.mkdir(parents=True, exist_ok=True)
            with np.load(npz) as z:
                np.save(ids, z["topic_ids"])
                np.save(ctx, z["context_embeddings"])
        self.ids = np.load(ids, mmap_mode="r")
        self.mat = np.load(ctx, mmap_mode="r")
        self.index = {int(t): i for i, t in enumerate(self.ids)}

    def get(self, topic_ids):
        rows = [self.index.get(int(t)) for t in topic_ids]
        return rows


# DB 조회 (모두 content_id / topic_id 배열 파라미터, 임시 테이블 없음)
SQL_EVIDENCE_IDS = """
SELECT topic_id, evidence_id,
       md5(concat_ws('|', source_type, source_role, source_id, evidence_quote, exact_quote, quote_valid))
FROM enrichment.candidate_evidence
WHERE topic_id = ANY(%s) ORDER BY topic_id, evidence_id"""

SQL_EVIDENCE = """
SELECT topic_id, evidence_id, source_type, source_role, evidence_quote, exact_quote, quote_valid
FROM enrichment.candidate_evidence WHERE topic_id = ANY(%s) ORDER BY topic_id, evidence_id"""

SQL_B03 = """
SELECT c.topic_id, d.status, count(DISTINCT c.concept_id),
       md5(string_agg(DISTINCT c.concept_id, ',' ORDER BY c.concept_id))
FROM enrichment.concept_link_decision d
JOIN enrichment.topic_concept_candidate c USING (candidate_id)
WHERE d.policy_id = %s AND c.topic_id = ANY(%s)
GROUP BY 1, 2"""

# 작품 메타데이터 지문: 원천별로 md5 하나씩. 증분 실행에서 바뀐 작품만 상세 조회하는 데 쓴다.
SQL_WORK_FINGERPRINT = """
WITH ids AS (SELECT unnest(%(ids)s::bigint[]) AS content_id)
SELECT ids.content_id, md5(concat_ws('|',
  (SELECT md5(string_agg(k.source_name || ':' || k.keyword_normalized, ',' ORDER BY k.source_name, k.keyword_normalized))
     FROM public.content_keyword k WHERE k.content_id = ids.content_id),
  (SELECT md5(string_agg(b.concept_id, ',' ORDER BY b.concept_id))
     FROM dictionary_v2.book_content_concept_v3 b WHERE b.content_id = ids.content_id),
  (SELECT md5(string_agg(v.concept_id, ',' ORDER BY v.concept_id))
     FROM dictionary_v2.content_concept_v1 v WHERE v.content_id = ids.content_id),
  (SELECT md5(m.genres::text) FROM public.movie_detail m WHERE m.content_id = ids.content_id),
  (SELECT md5(t.genres::text) FROM public.tv_detail t WHERE t.content_id = ids.content_id),
  (SELECT md5(string_agg(es.metadata_hash, ',' ORDER BY be.book_edition_id))
     FROM public.book_edition be JOIN book_ingestion.edition_state es ON es.book_edition_id = be.book_edition_id
     WHERE be.content_id = ids.content_id),
  (SELECT md5(coalesce(s.categories, '') || array_to_string(s.category_codes, ','))
     FROM public.book_service_scope_v1 s WHERE s.content_id = ids.content_id)
))
FROM ids"""

SQL_RELEASE_INPUT = """
SELECT cr.release_id, cr.content_id, i.description_chars, i.wiki_chars, i.toc_chars,
       CASE WHEN jsonb_typeof(i.input_payload->'source_keyword_candidates') = 'array'
            THEN jsonb_array_length(i.input_payload->'source_keyword_candidates') END
FROM enrichment.content_release cr JOIN enrichment.content_input i ON i.input_id = cr.input_id
WHERE cr.release_id = ANY(%s)"""

SQL_KEYWORDS = """
SELECT content_id, source_name, keyword_normalized FROM public.content_keyword
WHERE content_id = ANY(%s) AND btrim(coalesce(keyword_normalized, '')) <> ''"""

SQL_CONCEPTS = """
SELECT b.content_id, 'book_content_concept_v3', c.concept_label
FROM dictionary_v2.book_content_concept_v3 b JOIN dictionary_v2.concept c USING (concept_id)
WHERE b.content_id = ANY(%(ids)s)
UNION ALL
SELECT v.content_id, 'content_concept_v1', c.concept_label
FROM dictionary_v2.content_concept_v1 v JOIN dictionary_v2.concept c USING (concept_id)
WHERE v.content_id = ANY(%(ids)s)"""

SQL_GENRES = """
SELECT d.content_id, coalesce(e->>'name', e #>> '{}')
FROM public.movie_detail d,
     jsonb_array_elements(CASE WHEN jsonb_typeof(d.genres) = 'array' THEN d.genres ELSE '[]'::jsonb END)
     WITH ORDINALITY AS x(e, ord)
WHERE d.content_id = ANY(%(ids)s)
UNION ALL
SELECT d.content_id, coalesce(e->>'name', e #>> '{}')
FROM public.tv_detail d,
     jsonb_array_elements(CASE WHEN jsonb_typeof(d.genres) = 'array' THEN d.genres ELSE '[]'::jsonb END)
     WITH ORDINALITY AS x(e, ord)
WHERE d.content_id = ANY(%(ids)s)"""

SQL_BOOK_META = """
WITH k AS (
    SELECT DISTINCT ON (be.content_id) be.content_id,
           es.metadata->>'kdc_code' AS kdc_code, es.metadata->>'kdc_name' AS kdc_name
    FROM public.book_edition be
    JOIN book_ingestion.edition_state es ON es.book_edition_id = be.book_edition_id
    WHERE be.content_id = ANY(%(ids)s)
    ORDER BY be.content_id, (es.metadata->>'kdc_code' ~ '^[0-9]{3}') DESC NULLS LAST,
             be.is_representative DESC, be.book_edition_id
)
SELECT c.content_id, k.kdc_code, k.kdc_name, s.categories, s.category_codes[1], s.classification
FROM unnest(%(ids)s::bigint[]) AS c(content_id)
LEFT JOIN k USING (content_id)
LEFT JOIN public.book_service_scope_v1 s USING (content_id)"""


# 특징 계산
def evidence_features(evs):
    kinds = [SOURCE_KIND.get(e["source_type"], e["source_type"]) for e in evs]
    n_sent = sum(len([s for s in SENT_SPLIT.split((e["quote"] or "").strip()) if s]) for e in evs)
    c = Counter(kinds)
    return {
        "n_evidence": len(evs),
        "n_evidence_sources": len(set(kinds)),
        "evidence_sources": sorted(set(kinds)),
        "n_evidence_desc": c.get("desc", 0),
        "n_evidence_wiki": c.get("wiki", 0),
        "n_evidence_toc": c.get("toc", 0),
        "n_evidence_sentences": n_sent,
        "single_sentence_evidence": len(evs) == 1 and n_sent <= 1,
        "toc_only": bool(evs) and all(k == "toc" for k in kinds),
        "n_evidence_invalid": sum(1 for e in evs if not (e["exact_quote"] and e["quote_valid"])),
    }


def topic_row(t, evs, b03, serving, toc_hold, work, aux_hash, input_hash, content_hash, topic_set_hash):
    anchors = anchor_keys(t)
    kw = work["keyword_keys"]
    gk = work["genre_keys"]
    n_kw_match = sum(1 for a in anchors if a in kw)
    n_gen_match = sum(1 for a in anchors if a in gk) + (1 if norm_key(t["topic_type"]) in gk else 0)
    s = serving.get(int(t["topic_id"]), {})
    row = {
        "topic_id": int(t["topic_id"]), "content_id": int(t["content_id"]),
        "content_type": t["content_type"], "release_id": int(t["release_id"]),
        "input_hash": input_hash, "topic_content_hash": content_hash, "aux_hash": aux_hash,
        "work_meta_hash": work["work_meta_hash"], "work_topic_set_hash": topic_set_hash,
        "feature_version": FEATURE_VERSION, "source_snapshot_id": SNAP,
        "topic_type": t["topic_type"], "evidence_level": t["evidence_level"], "confidence": t["confidence"],
        "semantic_review_status": t["semantic_review_status"],
        "b04_toc_hold": int(t["topic_id"]) in toc_hold,
        **evidence_features(evs),
        "n_anchors": len(anchors), "anchor_keys": anchors,
        "n_source_keywords": len(t.get("source_keywords") or []),
        "b03_accepted_n": b03.get("ACCEPTED", 0), "b03_held_n": b03.get("HELD", 0),
        "b03_rejected_n": b03.get("REJECTED", 0),
        "n_anchor_keyword_match": n_kw_match if kw else None,
        "anchor_matches_work_keyword": (n_kw_match > 0) if kw else None,
        "n_anchor_genre_match": n_gen_match if gk else None,
        "work_genre_match": (n_gen_match > 0) if gk else None,
        "n_serving_edges": s.get("n_serving_edges", 0), "n_primary": s.get("n_primary", 0),
        "n_expansion": s.get("n_expansion", 0), "n_quality_gate_passed": s.get("n_quality_gate_passed", 0),
        "best_ce": s.get("best_ce"), "n_inbound_edges": s.get("n_inbound_edges", 0),
    }
    return row


def sibling_rows(work_topics, emb: Embeddings, work_hash):
    """같은 작품 안 토픽의 context 임베딩 신호. centroid_cos 는 중요도가 아니라 신호로만 저장한다."""
    tids = sorted(work_topics)
    idx = emb.get(tids)
    have = [(t, i) for t, i in zip(tids, idx) if i is not None]
    out = {t: {"topic_id": t, "n_topics_in_work": len(tids), "max_cos_to_sibling": None,
               "centroid_cos": None, "has_embedding": False, "work_hash": work_hash} for t in tids}
    if have:
        M = np.asarray(emb.mat[[i for _, i in have]], dtype=np.float64)
        M = M / np.linalg.norm(M, axis=1, keepdims=True)
        S = M @ M.T
        cen = M.mean(axis=0)
        cen = cen / np.linalg.norm(cen)
        cc = M @ cen
        for k, (t, _) in enumerate(have):
            o = out[t]
            o["has_embedding"] = True
            o["centroid_cos"] = round(float(cc[k]), 6)
            if len(have) > 1:
                o["max_cos_to_sibling"] = round(float(np.max(np.delete(S[k], k))), 6)
    return list(out.values())


def corpus_stats(topic_df: pd.DataFrame):
    """앵커별 작품 df (P13 코퍼스 기준) 와 idf = ln(N/df)."""
    n_works = int(topic_df["content_id"].nunique())
    works_by_anchor = defaultdict(set)
    for cid, keys in zip(topic_df["content_id"], topic_df["anchor_keys"]):
        for k in keys:
            works_by_anchor[k].add(int(cid))
    a = pd.DataFrame({"anchor_key": list(works_by_anchor),
                      "work_df": [len(v) for v in works_by_anchor.values()]})
    a["idf"] = np.log(n_works / a["work_df"]).round(6)
    a = a.sort_values("anchor_key").reset_index(drop=True)
    return n_works, a


def corpus_snapshot_id(topic_df):
    # 코퍼스 = (topic_id, content_id, 앵커 키 목록) 집합 + 통계 계산식 버전. 코드 해시와 무관
    lines = sorted(f"{t}:{c}:{'|'.join(sorted(a))}" for t, c, a in
                   zip(topic_df["topic_id"], topic_df["content_id"], topic_df["anchor_keys"]))
    return "cs-" + sha256_bytes((CORPUS_STATS_VERSION + "\n" + "\n".join(lines)).encode())[:16]


def generality(anchor_lists, df_map, idf_map, hub_df_threshold):
    rows = []
    for keys in anchor_lists:
        dfs = [df_map[k] for k in keys]
        idfs = [idf_map[k] for k in keys]
        rows.append({
            "anchor_df": dfs,
            "min_anchor_df": min(dfs) if dfs else None,
            "median_anchor_df": float(statistics.median(dfs)) if dfs else None,
            "max_anchor_df": max(dfs) if dfs else None,
            "mean_anchor_idf": round(float(np.mean(idfs)), 6) if idfs else None,
            "min_anchor_idf": min(idfs) if idfs else None,
            "is_hub_anchor": (max(dfs) > hub_df_threshold) if (dfs and hub_df_threshold is not None) else None,
        })
    return rows


# 메인
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["full", "incremental"], required=True)
    ap.add_argument("--since-manifest", type=Path)
    ap.add_argument("--out", type=Path, default=HERE / "runs")
    ap.add_argument("--run-id")
    ap.add_argument("--exclude-content-ids", type=Path, help="시험용: 제외할 content_id JSON 배열")
    ap.add_argument("--hub-df-threshold", type=int, default=None,
                    help="지정하지 않으면 is_hub_anchor 는 NULL (임계값 미정, df 만 저장)")
    ap.add_argument("--b03-policy-id", type=int, default=B03_POLICY_ID)
    ap.add_argument("--corpus-stats-dir", type=Path, default=HERE / "corpus_stats",
                    help="corpus_stats 저장 위치 (시험용 scratch 빌드는 별도 폴더 권장)")
    for k, v in DEFAULTS.items():
        ap.add_argument(f"--{k.replace('_', '-')}", type=Path, default=v)
    args = ap.parse_args()
    if args.mode == "incremental" and not args.since_manifest:
        sys.exit("--mode incremental 에는 --since-manifest 가 필요합니다")

    t_start = time.time()
    run_id = args.run_id or dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    out = args.out / run_id
    out.mkdir(parents=True, exist_ok=False)
    exclude = set(json.loads(args.exclude_content_ids.read_text())) if args.exclude_content_ids else set()

    # ---- 입력 파일 지문
    inputs = {}
    for k in DEFAULTS:
        p = getattr(args, k)
        inputs[k] = {"path": str(p), "sha256": sha256_file(p), "bytes": p.stat().st_size}
    if args.exclude_content_ids:
        inputs["exclude_content_ids"] = {"path": str(args.exclude_content_ids),
                                         "sha256": sha256_file(args.exclude_content_ids), "n": len(exclude)}

    topics = load_topics(args.topics, exclude)
    tid_list = [int(t["topic_id"]) for t in topics]
    cids = sorted({int(t["content_id"]) for t in topics})
    rel_ids = sorted({int(t["release_id"]) for t in topics})
    toc_hold = set(json.loads(args.toc_hold.read_text())["hold_topic_ids"])
    serving = load_serving(args.serving)
    emb = Embeddings(args.embeddings, inputs["embeddings"]["sha256"])

    prev = None
    if args.mode == "incremental":
        pm = json.loads(args.since_manifest.read_text())
        pdir = args.since_manifest.parent
        prev = {
            "manifest": pm,
            "T": read_pq(pdir / "topic_intrinsic.parquet"),
            "W": read_pq(pdir / "work_features.parquet"),
            "S": read_pq(pdir / "topic_sibling.parquet"),
        }

    db = RODB()
    dbinfo = db.info()

    # ---- 1) 모든 토픽의 해시 입력(가벼운 조회): 증거 id, B03 집계, 작품 메타 지문
    ev_ids = defaultdict(list)
    for tid, eid, emd5 in db.q("evidence_ids", SQL_EVIDENCE_IDS, (tid_list,)):
        ev_ids[int(tid)].append([int(eid), emd5])
    b03, b03_sig = defaultdict(dict), defaultdict(dict)
    for tid, st, n, cmd5 in db.q("b03_policy_counts", SQL_B03, (args.b03_policy_id, tid_list)):
        b03[int(tid)][st] = int(n)
        b03_sig[int(tid)][st] = cmd5
    wfp = {int(c): h for c, h in db.q("work_fingerprint", SQL_WORK_FINGERPRINT, {"ids": cids})}
    rel_input = {int(r[0]): r for r in db.q("release_input", SQL_RELEASE_INPUT, (rel_ids,))}

    by_work = defaultdict(list)
    for t in topics:
        by_work[int(t["content_id"])].append(t)

    work_meta_hash = {}
    for c in cids:
        rid = int(by_work[c][0]["release_id"])
        r = rel_input.get(rid)
        work_meta_hash[c] = jhash([wfp.get(c), list(map(lambda x: None if x is None else int(x), r[2:])) if r else None])[:32]

    # 해시 구성 (DESIGN.md '해시 구성')
    #  topic_content_hash : 토픽 이름·맥락·근거(id+내용 md5)·앵커
    #  aux_hash           : B03 결정(상태별 개념 집합 md5), B04 서빙 연결 요약, TOC 보류, 토픽 메타
    #  work_meta_hash     : 작품 키워드·개념·장르·KDC·카테고리·추출 입력 길이와 키워드 수
    #  work_topic_set_hash: 같은 작품의 토픽 (topic_id, topic_content_hash) 목록
    #  input_hash         : 위 네 개 + feature_version + 코드 sha256  (코퍼스 통계는 넣지 않는다)
    topic_content_hash, aux_hash = {}, {}
    for t in topics:
        tid = int(t["topic_id"])
        topic_content_hash[tid] = jhash({
            "name": t["original_name"], "context": t["context_text"],
            "evidence": sorted(ev_ids.get(tid, [])),
            "anchors": sorted(anchor_keys(t)),
        })[:32]
        aux_hash[tid] = jhash({
            "b03": b03_sig.get(tid, {}), "serving": serving.get(tid), "toc_hold": tid in toc_hold,
            "topic_meta": [t["topic_type"], t["evidence_level"], t["confidence"], t["semantic_review_status"],
                           len(t.get("source_keywords") or []), int(t["release_id"])],
        })[:32]

    work_topic_set_hash, work_hash = {}, {}
    for c in cids:
        work_topic_set_hash[c] = jhash(sorted((int(t["topic_id"]), topic_content_hash[int(t["topic_id"])])
                                              for t in by_work[c]))[:32]
        work_hash[c] = jhash([work_topic_set_hash[c], work_meta_hash[c], FEATURE_VERSION, CODE_SHA256])[:32]
    input_hash = {}
    for t in topics:
        tid, c = int(t["topic_id"]), int(t["content_id"])
        input_hash[tid] = jhash([topic_content_hash[tid], aux_hash[tid], work_meta_hash[c],
                                 work_topic_set_hash[c], FEATURE_VERSION, CODE_SHA256])[:32]

    # ---- 2) 재계산 대상 결정
    row_hash_now = input_hash
    if prev:
        prevT = prev["T"].set_index("topic_id")
        reuse_t = {tid for tid, h in row_hash_now.items() if tid in prevT.index and prevT.at[tid, "input_hash"] == h}
        prevW = prev["W"].set_index("content_id")
        reuse_w = {c for c in cids if c in prevW.index and prevW.at[c, "work_hash"] == work_hash[c]}
    else:
        reuse_t, reuse_w = set(), set()
    todo_t = [t for t in topics if int(t["topic_id"]) not in reuse_t]
    todo_w = [c for c in cids if c not in reuse_w]
    need_meta = sorted({int(t["content_id"]) for t in todo_t} | set(todo_w))

    # ---- 3) 상세 조회는 재계산 대상만
    kw_keys, kw_sources, n_kw = defaultdict(set), defaultdict(set), Counter()
    for c, src, k in db.q("keywords", SQL_KEYWORDS, (need_meta,)):
        kw_keys[int(c)].add(norm_key(k)); kw_sources[int(c)].add(src); n_kw[int(c)] += 1
    con_keys, n_con, con_sources = defaultdict(set), Counter(), defaultdict(set)
    for c, src, lab in db.q("concepts", SQL_CONCEPTS, {"ids": need_meta}):
        con_keys[int(c)].add(norm_key(lab)); n_con[int(c)] += 1; con_sources[int(c)].add(src)
    genres = defaultdict(list)
    for c, g in db.q("genres", SQL_GENRES, {"ids": need_meta}):
        if g and g.strip() and g.strip() not in genres[int(c)]:
            genres[int(c)].append(g.strip())
    book_meta = {int(r[0]): r for r in db.q("book_meta", SQL_BOOK_META, {"ids": need_meta})}
    evs = defaultdict(list)
    todo_tids = [int(t["topic_id"]) for t in todo_t]
    for tid, eid, st, role, quote, exact, valid in db.q("evidence", SQL_EVIDENCE, (todo_tids,)):
        evs[int(tid)].append({"evidence_id": eid, "source_type": st, "role": role, "quote": quote,
                              "exact_quote": exact, "quote_valid": valid})
    db.close()

    def work_info(c):
        return {"keyword_keys": kw_keys[c] | con_keys[c],
                "genre_keys": {norm_key(g) for g in genres[c]},
                "work_meta_hash": work_meta_hash[c]}

    # ---- 4) stage T
    new_T = [topic_row(t, evs.get(int(t["topic_id"]), []), b03.get(int(t["topic_id"]), {}), serving, toc_hold,
                       work_info(int(t["content_id"])), aux_hash[int(t["topic_id"])], input_hash[int(t["topic_id"])],
                       topic_content_hash[int(t["topic_id"])], work_topic_set_hash[int(t["content_id"])])
             for t in todo_t]
    T = cast(pd.DataFrame(new_T)) if new_T else prev["T"].iloc[0:0]
    if prev and reuse_t:
        T = pd.concat([prev["T"][prev["T"]["topic_id"].isin(reuse_t)], T], ignore_index=True)
    T = T.sort_values("topic_id").reset_index(drop=True)

    # ---- 5) stage W + S
    new_W, new_S = [], []
    for c in todo_w:
        ts = by_work[c]
        ctype = ts[0]["content_type"]
        rid = int(ts[0]["release_id"])
        r = rel_input.get(rid)
        bm = book_meta.get(c)
        kdc = bm[1] if bm else None
        n_input_kw = int(r[5]) if r and r[5] is not None else None
        new_W.append({
            "content_id": c, "content_type": ctype, "release_id": rid,
            "work_hash": work_hash[c], "work_meta_hash": work_meta_hash[c],
            "n_topics_in_work": len(ts),
            "desc_chars": int(r[2]) if r and r[2] is not None else None,
            "wiki_chars": int(r[3]) if r and r[3] is not None else None,
            "toc_chars": int(r[4]) if r and r[4] is not None else None,
            "n_input_keywords": n_input_kw,
            "extracted_without_keywords": (n_input_kw == 0) if n_input_kw is not None else None,
            "genres": genres[c], "n_genres": len(genres[c]),
            "kdc_code": kdc, "kdc_valid": bool(kdc and re.match(r"^[0-9]{3}", kdc)),
            "kdc_name": bm[2] if bm else None,
            "yes24_category": bm[3] if bm else None, "yes24_category_code": bm[4] if bm else None,
            "book_service_classification": bm[5] if bm else None,
            "n_work_keywords": n_kw[c], "keyword_sources": sorted(kw_sources[c]),
            "n_work_concepts": n_con[c], "concept_sources": sorted(con_sources[c]),
            "has_keywords": n_kw[c] > 0, "has_concepts": n_con[c] > 0, "has_genres": len(genres[c]) > 0,
            "has_kdc": bool(kdc and re.match(r"^[0-9]{3}", kdc)),
            "has_yes24_category": bool(bm and bm[3] and bm[3].strip()),
        })
        new_S += sibling_rows([int(t["topic_id"]) for t in ts], emb, work_hash[c])
    W = cast(pd.DataFrame(new_W)) if new_W else prev["W"].iloc[0:0]
    S = cast(pd.DataFrame(new_S)) if new_S else prev["S"].iloc[0:0]
    if prev and reuse_w:
        W = pd.concat([prev["W"][prev["W"]["content_id"].isin(reuse_w)], W], ignore_index=True)
        S = pd.concat([prev["S"][prev["S"]["topic_id"].isin(
            [int(t["topic_id"]) for c in reuse_w for t in by_work[c]])], S], ignore_index=True)
    W = cast(W.sort_values("content_id").reset_index(drop=True))
    S = cast(S.sort_values("topic_id").reset_index(drop=True))
    T = cast(T)

    # ---- 6) stage C (corpus_stats, write-once)
    csid = corpus_snapshot_id(T)
    n_works, A = corpus_stats(T)
    cdir = args.corpus_stats_dir / csid
    a_hash = sha256_bytes(A.to_csv(index=False).encode())
    if cdir.exists():
        old = json.loads((cdir / "corpus_stats.json").read_text())
        if old["anchor_table_sha256"] != a_hash or old["n_works"] != n_works:
            sys.exit(f"[error] corpus_stats/{csid} 가 이미 있고 내용이 다릅니다. 덮어쓰지 않습니다.")
        corpus_status = "REUSED_IDENTICAL"
    else:
        cdir.mkdir(parents=True)
        A.to_parquet(cdir / "anchor_df.parquet", index=False)
        (cdir / "corpus_stats.json").write_text(json.dumps({
            "corpus_snapshot_id": csid, "source_snapshot_id": SNAP, "n_works": n_works,
            "n_topics": len(T), "n_anchor_keys": len(A), "anchor_table_sha256": a_hash,
            "idf_formula": "ln(n_works / work_df)", "created_by_run": run_id}, ensure_ascii=False, indent=1))
        corpus_status = "CREATED"
    df_map = dict(zip(A["anchor_key"], A["work_df"]))
    idf_map = dict(zip(A["anchor_key"], A["idf"]))

    # ---- 7) 조립
    G = cast(pd.DataFrame(generality(T["anchor_keys"], df_map, idf_map, args.hub_df_threshold)))
    G.insert(0, "topic_id", T["topic_id"].values)
    wcols = ["content_id", "desc_chars", "toc_chars", "wiki_chars", "n_input_keywords",
             "extracted_without_keywords", "genres", "kdc_code", "kdc_name", "yes24_category", "yes24_category_code"]
    F = (T
         .merge(S.drop(columns=["work_hash"]), on="topic_id", how="left", validate="1:1")
         .merge(G, on="topic_id", how="left", validate="1:1")
         .merge(W[wcols], on="content_id", how="left", validate="m:1"))
    F.insert(F.columns.get_loc("feature_version") + 1, "corpus_snapshot_id", csid)
    F = cast(F.sort_values("topic_id").reset_index(drop=True))

    def content_hash(df):
        return sha256_bytes(df.to_json(orient="records", force_ascii=False, double_precision=15).encode())

    T.to_parquet(out / "topic_intrinsic.parquet", index=False)
    W.to_parquet(out / "work_features.parquet", index=False)
    S.to_parquet(out / "topic_sibling.parquet", index=False)
    F.to_parquet(out / "topic_features.parquet", index=False)
    F.sample(n=min(200, len(F)), random_state=20261213).sort_values("topic_id").to_csv(
        out / "topic_features_sample.csv", index=False)

    code = {Path(__file__).name: CODE_SHA256}
    manifest = {
        "run_id": run_id, "mode": args.mode, "feature_version": FEATURE_VERSION,
        "source_snapshot_id": SNAP, "corpus_snapshot_id": csid, "corpus_stats_version": CORPUS_STATS_VERSION,
        "corpus_stats_dir": str(args.corpus_stats_dir), "corpus_stats_status": corpus_status,
        "since_manifest": str(args.since_manifest) if args.since_manifest else None,
        "since_run_id": prev["manifest"]["run_id"] if prev else None,
        "hub_df_threshold": args.hub_df_threshold, "b03_policy_id": args.b03_policy_id,
        "inputs": inputs, "db": dbinfo, "db_queries": db.query_log, "code_sha256": code,
        "counts": {
            "topics": len(F), "works": len(W), "excluded_works": len(exclude),
            "topic_rows_recomputed": len(todo_t), "topic_rows_reused": len(reuse_t),
            "work_rows_recomputed": len(todo_w), "work_rows_reused": len(reuse_w),
            "anchor_keys": len(A),
        },
        "content_sha256": {
            "topic_features": content_hash(F), "work_features": content_hash(W),
            "topic_intrinsic": content_hash(T), "topic_sibling": content_hash(S),
        },
        "elapsed_sec": round(time.time() - t_start, 1),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1, default=str))
    print(json.dumps({k: manifest[k] for k in ["run_id", "mode", "corpus_snapshot_id", "counts", "elapsed_sec"]},
                     ensure_ascii=False))
    print(f"content_sha256.topic_features={manifest['content_sha256']['topic_features']}")
    print(f"out={out}")


if __name__ == "__main__":
    main()
