"""원작 신호용 위키데이터 조회 (작품 단위, LLM 없음).

1. 원작 관련 영화(KMDb 원작자·원작 노드·TMDB 원작 크레딧)의 TMDB external_ids.wikidata_id 를 모은다.
2. wbgetentities 로 영화 엔티티의 P144(based on), P179(series), P1877(after a work by) 를 받는다.
3. P144 대상(원작 작품)을 다시 받아 라벨, P50(저자), P179(시리즈), P31, kowiki 제목을 얻는다.
4. 저자 QID 의 한국어 라벨과 별칭을 받는다.

결과는 --out 아래 jsonl 캐시에만 저장한다(재실행 시 캐시 재사용). DB 에는 쓰지 않는다.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from build_relations.enrichment_book_v2.input_builder import load_dsn  # noqa: E402

API = "https://www.wikidata.org/w/api.php"
UA = "content-exploration-research/0.1 (original-work matching; batch lookup)"

SQL_MOVIES = """
WITH orig AS (
    SELECT content_id FROM public.content_entity WHERE link_role IN ('original_author', 'original_story')
    UNION
    SELECT sm.content_id FROM public.content_source_map sm
    JOIN public.raw_tmdb_movie r ON r.tmdb_id::text = sm.source_id::text
    WHERE sm.source_name = 'tmdb_movie'
      AND jsonb_path_exists(r.raw_payload, '$.credits.crew[*] ? (@.job == "Novel" || @.job == "Book" || @.job == "Original Story" || @.job == "Short Story" || @.job == "Comic Book" || @.job == "Graphic Novel" || @.job == "Story")')
)
SELECT DISTINCT sm.content_id, r.raw_payload->'external_ids'->>'wikidata_id' AS qid
FROM orig o
JOIN public.content c ON c.content_id = o.content_id AND c.content_type = 'movie' AND c.merge_status = 'ACTIVE'
JOIN public.content_source_map sm ON sm.content_id = o.content_id AND sm.source_name = 'tmdb_movie'
JOIN public.raw_tmdb_movie r ON r.tmdb_id::text = sm.source_id::text
WHERE r.raw_payload->'external_ids'->>'wikidata_id' IS NOT NULL
"""


def fetch(ids: list[str]) -> dict:
    params = {"action": "wbgetentities", "ids": "|".join(ids), "format": "json",
              "props": "labels|aliases|claims|sitelinks|descriptions", "languages": "ko|en|ja",
              "sitefilter": "kowiki|enwiki"}
    req = urllib.request.Request(API + "?" + urllib.parse.urlencode(params), headers={"User-Agent": UA})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r).get("entities", {})
        except Exception as e:  # 네트워크 오류는 지수 백오프
            wait = 2 ** attempt
            print(f"retry {attempt + 1} after {wait}s: {e}", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError("wikidata fetch failed")


def slim(ent: dict) -> dict:
    claims = ent.get("claims", {})

    def vals(p):
        out = []
        for c in claims.get(p, []):
            v = c.get("mainsnak", {}).get("datavalue", {}).get("value")
            if isinstance(v, dict) and "id" in v:
                out.append(v["id"])
        return out

    return {
        "qid": ent.get("id"),
        "labels": {k: v["value"] for k, v in ent.get("labels", {}).items()},
        "aliases": {k: [a["value"] for a in v] for k, v in ent.get("aliases", {}).items()},
        "descriptions": {k: v["value"] for k, v in ent.get("descriptions", {}).items()},
        "sitelinks": {k: v["title"] for k, v in ent.get("sitelinks", {}).items()},
        "P31": vals("P31"), "P144": vals("P144"), "P179": vals("P179"), "P50": vals("P50"),
        "P1877": vals("P1877"), "P58": vals("P58"), "P407": vals("P407"),
    }


class Cache:
    def __init__(self, path: Path):
        self.path = path
        self.data = {}
        if path.exists():
            for line in path.open(encoding="utf-8"):
                d = json.loads(line)
                self.data[d["qid"]] = d

    def get_many(self, qids):
        need = sorted({q for q in qids if q and q not in self.data})
        with self.path.open("a", encoding="utf-8") as f:
            for i in range(0, len(need), 50):
                ents = fetch(need[i:i + 50])
                for q, ent in ents.items():
                    d = slim(ent) if "missing" not in ent else {"qid": q, "missing": True}
                    self.data[q] = d
                    f.write(json.dumps(d, ensure_ascii=False) + "\n")
                time.sleep(0.5)
                print(f"  fetched {min(i + 50, len(need))}/{len(need)}", file=sys.stderr)
        return {q: self.data.get(q) for q in qids}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--env-file", type=Path, default=ROOT / ".env")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    with psycopg.connect(load_dsn(args.env_file), row_factory=dict_row) as conn:
        conn.read_only = True
        movies = conn.execute(SQL_MOVIES).fetchall()
    (args.out / "movie_qids.json").write_text(json.dumps(
        [{"content_id": m["content_id"], "qid": m["qid"]} for m in movies], ensure_ascii=False), encoding="utf-8")
    print("movies with qid", len(movies))

    cache = Cache(args.out / "entities.jsonl")
    m_ents = cache.get_many([m["qid"] for m in movies])
    works = {q for e in m_ents.values() if e for q in e.get("P144", []) + e.get("P1877", [])}
    series = {q for e in m_ents.values() if e for q in e.get("P179", [])}
    print("movies with P144", sum(1 for e in m_ents.values() if e and e.get("P144")),
          "| original works", len(works), "| series", len(series))
    w_ents = cache.get_many(sorted(works | series))
    people = {q for e in w_ents.values() if e for q in e.get("P50", [])}
    people |= {q for e in m_ents.values() if e for q in e.get("P1877", []) + e.get("P58", [])}
    more_series = {q for e in w_ents.values() if e for q in e.get("P179", [])} - series
    cache.get_many(sorted(people | more_series))
    print("people", len(people), "| total cached", len(cache.data))


if __name__ == "__main__":
    main()
