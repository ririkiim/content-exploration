#!/usr/bin/env python3
"""
작품별 '대표 키워드 N개' 선택 실험 (MMR 기반 다양성 재순위화).  ※ DB 변경 없음, LLM/Wikidata 호출 없음.

목표: 서로 비슷한 키워드를 N개 뽑는 것이 아니라, 서로 다른 탐색 방향을 열어 주는 키워드 N개를 고른다.
중복 억제 != 키워드 통합. 원본 키워드는 그대로 두고, '한 화면에서 같이 고르지 않을 뿐'이다.

파이프라인 (작품 1개 기준)
  1) 후보 생성   : 작품 자신의 키워드 (+ 선택) LLM 토픽 CSV (+ 선택) 임베딩 이웃 키워드
  2) 대표성      : 키워드 특이성(idf, 흔한 키워드일수록 낮음) x 출처 가중치
  3) 확장성      : 이 키워드로 연결되는 '다른 작품' 수 (자기 작품 제외, 관계 엣지 1홉 포함). 너무 적거나(고립) 너무 많으면(허브) 감점
  4) 선택(MMR)   : score = lambda*utility - (1-lambda)*max_sim(이미 고른 키워드)
                   sim = alpha*임베딩 코사인 + (1-alpha)*연결 작품 집합 Jaccard   (EXACT/CLOSE 엣지로 이어진 쌍은 sim=1)
  비교 기준선    : (A) 대표성 상위 N개, (B) utility 상위 N개(다양성 없음), (C) MMR

지표(각 선택 N개 집합): 연결 작품 합집합 크기(클수록 넓게 열림), 평균 쌍별 Jaccard(작을수록 방향이 다름), 평균 쌍별 코사인.
가중치/임계값은 모두 '튜닝 안 한 초기값'이다. 결과를 눈으로 보고 판단하기 위한 도구이지 최적화 도구가 아니다.

준비
  pip install sentence-transformers numpy
  # 폴더 위치: term_dictionary/runs/impact_20261109/policy_eval/representative_keywords/select_representative_keywords.py
  # 필요 파일: impact_20261109/input/*.csv (content, content_keyword 등 기존 내보내기), policy_eval/network_exp/edges.csv (선택)

실행 예
  cd term_dictionary/runs/impact_20261109/policy_eval/representative_keywords
  python3 select_representative_keywords.py --works "1987" "올드보이" "기생충" --n 3
  python3 select_representative_keywords.py --auto-sample 20 --n 4 --lam 0.6 --alpha 0.5
  python3 select_representative_keywords.py --works "어느 작품" --topics-csv topics.csv --expand-neighbors 10

토픽 CSV (키워드가 없는 작품용, LLM 토픽 확인 결과)  헤더: content_id,topic[,weight]
  12345,국가 폭력
  12345,언론 통제
  (topic 이 기존 키워드 어휘에 없으면 임베딩 이웃 키워드의 작품들을 근거로 확장성을 추정한다)

출력: ./out/report.md, ./out/results.json, ./emb_cache_*.npz (임베딩 캐시)
"""
import os, sys, re, csv, json, math, hashlib, argparse, collections, statistics
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
H = os.path.dirname(os.path.dirname(HERE))            # .../impact_20261109
sys.path.insert(0, H)
import impact_lib as IL                                # noqa: E402

nk = IL.norm
han = lambda t: bool(re.search("[가-힣]", t))

# ------------------------------------------------------------------ 데이터 로드
def load_data(edges_csv, min_edge_w, include_candidates):
    d = IL.D()
    c2n = {c: {nk(n): n for n in names} for c, names in d.c_kws.items()}      # content -> {node: 원문 키워드}
    n2c = collections.defaultdict(set)
    for c, m in c2n.items():
        for n in m:
            n2c[n].add(c)
    names = {}                                                                 # node -> 원문 (표시용)
    for m in c2n.values():
        for n, o in m.items():
            names.setdefault(n, o)
    adj = collections.defaultdict(set); same = set()
    if edges_csv and os.path.exists(edges_csv):
        for r in csv.DictReader(open(edges_csv, encoding="utf-8-sig", newline="")):
            t, w = r["type"], float(r["weight"])
            if t == "CTRL_e5_only" and not include_candidates:     # E5 단독 후보는 기본 제외
                continue
            if w < min_edge_w:
                continue
            a, b = r["node_a"], r["node_b"]
            adj[a].add(b); adj[b].add(a)
            if t in ("EXACT_code", "SAME_human", "SAME_llm"):
                same.add(frozenset((a, b)))
    return d, c2n, n2c, names, adj, same

# ------------------------------------------------------------------ 임베딩 (E5, 캐시)
class Emb:
    def __init__(self, model_name):
        self.model_name = model_name
        self.path = os.path.join(HERE, "emb_cache_" + re.sub(r"[^A-Za-z0-9]+", "_", model_name) + ".npz")
        self.vec = {}
        if os.path.exists(self.path):
            z = np.load(self.path, allow_pickle=True)
            self.vec = dict(zip(z["names"].tolist(), z["vecs"]))
        self._model = None

    def _load(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer
            self._model = SentenceTransformer(self.model_name)
        return self._model

    def get(self, texts):
        missing = [t for t in dict.fromkeys(texts) if t not in self.vec]
        if missing:
            m = self._load()
            v = m.encode(["query: " + t for t in missing], normalize_embeddings=True, batch_size=64, show_progress_bar=len(missing) > 200)
            for t, x in zip(missing, v):
                self.vec[t] = x.astype(np.float32)
            np.savez(self.path, names=np.array(list(self.vec), dtype=object), vecs=np.stack(list(self.vec.values())))
        return {t: self.vec[t] for t in texts}

# ------------------------------------------------------------------ 점수 함수 (모두 미튜닝 초기값)
SRC_W = {"own": 1.0, "llm_topic": 0.9, "neighbor": 0.5}
HUB_REACH = 500          # 연결 작품이 이보다 많으면 허브로 보고 감점
def relevance(df, n_works, src):
    idf = math.log((n_works + 1) / (df + 1)) / math.log(n_works + 1)    # 0~1, 흔할수록 낮음
    return idf * SRC_W[src]
def expandability(r):
    s = min(1.0, math.log1p(r) / math.log1p(50))                         # 50개 작품과 연결되면 만점
    return s * (HUB_REACH / r) if r > HUB_REACH else s
def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)

# ------------------------------------------------------------------ 후보 생성
def build_candidates(work, c2n, n2c, names, adj, emb, n_works, topics, expand_k, proxy_tau, vocab_vec):
    cands = {}
    def reach_of(node):
        s = set(n2c.get(node, ()))
        for m in adj.get(node, ()):
            s |= n2c.get(m, ())
        s.discard(work)
        return s
    for node, orig in c2n.get(work, {}).items():
        r = reach_of(node)
        cands[node] = dict(node=node, name=orig, src="own", df=len(n2c[node]), reach=r)
    # LLM 토픽 (키워드 어휘에 없을 수 있음)
    for t in topics.get(work, []):
        node = nk(t)
        if node in cands:
            continue
        if node in n2c:
            r = reach_of(node); df = len(n2c[node])
        else:                                                              # 어휘 밖 토픽: 임베딩 이웃 키워드의 작품으로 확장성 추정
            r, df = proxy_reach(t, emb, vocab_vec, n2c, proxy_tau, work, c2n)
        cands[node] = dict(node=node, name=t, src="llm_topic", df=df, reach=r)
    # 임베딩 이웃 키워드 (후보가 부족할 때)
    if expand_k > 0 and cands:
        cn = [c["name"] for c in cands.values()]
        cv = emb.get(cn); centroid = np.mean([cv[x] for x in cn], axis=0); centroid /= (np.linalg.norm(centroid) + 1e-9)
        sims = vocab_vec["M"] @ centroid
        for i in np.argsort(-sims)[: expand_k + len(cands)]:
            node = vocab_vec["nodes"][i]
            if node in cands or sims[i] < proxy_tau:
                continue
            cands[node] = dict(node=node, name=names[node], src="neighbor", df=len(n2c[node]), reach=reach_of(node))
            if sum(1 for c in cands.values() if c["src"] == "neighbor") >= expand_k:
                break
    for c in cands.values():
        c["rel"] = relevance(c["df"], n_works, c["src"]); c["exp"] = expandability(len(c["reach"])); c["u"] = 0.5 * c["rel"] + 0.5 * c["exp"]
    return list(cands.values())

def proxy_reach(text, emb, vocab_vec, n2c, tau, work, c2n, k=5):
    v = emb.get([text])[text]; sims = vocab_vec["M"] @ v
    idx = [i for i in np.argsort(-sims)[:k] if sims[i] >= tau]
    r = set()
    dfs = []
    for i in idx:
        n = vocab_vec["nodes"][i]; r |= n2c[n]; dfs.append(len(n2c[n]))
    r.discard(work)
    return r, (int(statistics.median(dfs)) if dfs else 1)

# ------------------------------------------------------------------ MMR
def make_sim(emb, same, alpha):
    cache = {}
    def sim(a, b):
        k = (a["node"], b["node"])
        if k in cache:
            return cache[k]
        if frozenset((a["node"], b["node"])) in same:
            s = 1.0                                                      # 이미 EXACT/CLOSE 로 이어진 번역·동의 관계
        else:
            v = emb.get([a["name"], b["name"]]); cos = float(np.clip(v[a["name"]] @ v[b["name"]], 0, 1))
            s = alpha * cos + (1 - alpha) * jaccard(a["reach"], b["reach"])
        cache[k] = cache[(k[1], k[0])] = s
        return s
    return sim

def mmr(cands, n, lam, sim):
    sel, rest = [], sorted(cands, key=lambda c: (-c["u"], c["name"]))
    while rest and len(sel) < n:
        best = None
        for c in rest:
            pen, by = (0.0, None)
            if sel:
                pen, by = max(((sim(c, s), s) for s in sel), key=lambda x: x[0])
            score = lam * c["u"] - (1 - lam) * pen
            if best is None or score > best[0]:
                best = (score, c, pen, by)
        score, c, pen, by = best
        sel.append(dict(c, mmr=round(score, 4), max_sim=round(pen, 3), suppressed_similar_to=(by["name"] if by else "")))
        rest.remove(c)
    return sel

def metrics(sel, sim, emb):
    if not sel:
        return {}
    union = set().union(*[c["reach"] for c in sel])
    pairs = [(a, b) for i, a in enumerate(sel) for b in sel[i + 1:]]
    jac = [jaccard(a["reach"], b["reach"]) for a, b in pairs]
    v = emb.get([c["name"] for c in sel]); cos = [float(v[a["name"]] @ v[b["name"]]) for a, b in pairs]
    return dict(union_reach=len(union), mean_pair_jaccard=round(sum(jac) / len(jac), 3) if jac else 0.0, mean_pair_cos=round(sum(cos) / len(cos), 3) if cos else 0.0,
                mean_reach_per_keyword=round(sum(len(c["reach"]) for c in sel) / len(sel), 1))

# ------------------------------------------------------------------ 작품 찾기 / 출력
def find_work(q, d, c2n):
    qn = nk(q)
    exact = [c for c, r in d.content.items() if nk(r["title"]) == qn or nk(r["original_title"] or "") == qn]
    pool = exact or [c for c, r in d.content.items() if qn in nk(r["title"]) or qn in nk(r["original_title"] or "")]
    pool = [c for c in pool if c in c2n] or pool
    return max(pool, key=lambda c: len(c2n.get(c, {})), default=None)

def fmt_set(title, sel):
    return f"**{title}**\n\n| # | 키워드 | 출처 | 대표성 | 확장성 | 연결작품 수 | (MMR) 비슷한 선택 키워드 / 유사도 |\n|---|---|---|---|---|---|---|\n" + "\n".join(
        f"| {i} | {c['name']} | {c['src']} | {c['rel']:.2f} | {c['exp']:.2f} | {len(c['reach'])} | {c.get('suppressed_similar_to','')} {('/ ' + str(c.get('max_sim'))) if c.get('suppressed_similar_to') else ''} |" for i, c in enumerate(sel, 1))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--works", nargs="*", default=[]); ap.add_argument("--work-ids", nargs="*", default=[]); ap.add_argument("--auto-sample", type=int, default=0)
    ap.add_argument("--min-keywords", type=int, default=8, help="auto-sample 대상 최소 키워드 수")
    ap.add_argument("--n", type=int, default=3); ap.add_argument("--lam", type=float, default=0.6, help="MMR: 1에 가까울수록 대표성·확장성 중시, 0에 가까울수록 다양성 중시")
    ap.add_argument("--alpha", type=float, default=0.5, help="유사도에서 임베딩 코사인 비중 (나머지는 연결 작품 집합 Jaccard)")
    ap.add_argument("--model", default="intfloat/multilingual-e5-small"); ap.add_argument("--edges", default=os.path.join(os.path.dirname(HERE), "network_exp", "edges.csv"))
    ap.add_argument("--min-edge-weight", type=float, default=0.5); ap.add_argument("--include-candidates", action="store_true", help="E5 단독 후보 엣지 포함")
    ap.add_argument("--topics-csv", help="content_id,topic[,weight]"); ap.add_argument("--expand-neighbors", type=int, default=0, help="임베딩 이웃 키워드를 후보로 추가할 개수")
    ap.add_argument("--proxy-tau", type=float, default=0.85, help="어휘 밖 토픽·이웃 후보에 쓰는 최소 코사인")
    ap.add_argument("--out", default=os.path.join(HERE, "out"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    d, c2n, n2c, names, adj, same = load_data(a.edges, a.min_edge_weight, a.include_candidates)
    n_works = len(c2n)
    emb = Emb(a.model)
    topics = collections.defaultdict(list)
    if a.topics_csv:
        for r in csv.DictReader(open(a.topics_csv, encoding="utf-8-sig", newline="")):
            topics[str(r["content_id"])].append(r["topic"].strip())
    need_vocab = bool(a.expand_neighbors or topics)
    vocab_vec = None
    if need_vocab:
        nodes = sorted(names); v = emb.get([names[n] for n in nodes]); vocab_vec = dict(nodes=nodes, M=np.stack([v[names[n]] for n in nodes]))

    works = []
    for q in a.works:
        c = find_work(q, d, c2n)
        if c is None:
            print(f"[skip] 작품을 찾지 못함: {q}")
        else:
            works.append(c)
    works += [str(w) for w in a.work_ids]
    if a.auto_sample:
        pool = sorted([c for c, m in c2n.items() if len(m) >= a.min_keywords], key=lambda c: hashlib.sha1(("rep|" + c).encode()).hexdigest())
        works += pool[: a.auto_sample]
    works = list(dict.fromkeys(works))

    sim = make_sim(emb, same, a.alpha)
    report, results, agg = ["# 대표 키워드 선택 비교 (기준선 vs MMR)\n", f"설정: N={a.n}, lambda={a.lam}, alpha={a.alpha}, model={a.model}, 엣지 최소 가중치={a.min_edge_weight}\n"], [], collections.defaultdict(list)
    for w in works:
        r = d.content.get(w)
        if not r:
            print(f"[skip] content_id 없음: {w}"); continue
        cands = build_candidates(w, c2n, n2c, names, adj, emb, n_works, topics, a.expand_neighbors, a.proxy_tau, vocab_vec)
        title = f'{r["title"]} ({r["release_year"]}, id={w}, 후보 {len(cands)}개)'
        if len(cands) < 2:
            report.append(f"## {title}\n후보가 부족해 건너뜀 (키워드 없음 → --topics-csv 로 토픽 제공).\n"); continue
        A = sorted(cands, key=lambda c: (-c["rel"], c["name"]))[: a.n]
        B = sorted(cands, key=lambda c: (-c["u"], c["name"]))[: a.n]
        C = mmr(cands, a.n, a.lam, sim)
        m = {"A_대표성상위": metrics(A, sim, emb), "B_utility상위": metrics(B, sim, emb), "C_MMR": metrics(C, sim, emb)}
        for k, v in m.items():
            for kk, vv in v.items():
                agg[(k, kk)].append(vv)
        report.append(f"## {title}\n")
        report += [fmt_set("(A) 대표성 상위 N", A) + "\n", fmt_set("(B) 대표성+확장성 상위 N (다양성 없음)", B) + "\n", fmt_set("(C) MMR 선택", C) + "\n"]
        report.append("| 지표 | A | B | C |\n|---|---|---|---|\n" + "\n".join(f"| {kk} | {m['A_대표성상위'].get(kk)} | {m['B_utility상위'].get(kk)} | {m['C_MMR'].get(kk)} |" for kk in ("union_reach", "mean_pair_jaccard", "mean_pair_cos", "mean_reach_per_keyword")) + "\n")
        results.append(dict(content_id=w, title=r["title"], year=r["release_year"], n_candidates=len(cands), metrics=m,
                            selected={"A": [c["name"] for c in A], "B": [c["name"] for c in B], "C": [dict(name=c["name"], suppressed_similar_to=c["suppressed_similar_to"], max_sim=c["max_sim"]) for c in C]}))
    if results:
        report.append("## 전체 평균\n\n| 지표 | A | B | C |\n|---|---|---|---|")
        for kk in ("union_reach", "mean_pair_jaccard", "mean_pair_cos", "mean_reach_per_keyword"):
            report.append(f"| {kk} | " + " | ".join(f"{statistics.mean(agg[(k, kk)]):.3f}" for k in ("A_대표성상위", "B_utility상위", "C_MMR")) + " |")
    open(os.path.join(a.out, "report.md"), "w", encoding="utf-8").write("\n".join(report))
    json.dump(results, open(os.path.join(a.out, "results.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("\n".join(report[-8:]) if results else "결과 없음")
    print(f"\n저장: {os.path.join(a.out, 'report.md')}")

if __name__ == "__main__":
    main()
