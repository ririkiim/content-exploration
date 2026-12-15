
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

# 프로젝트 루트의 .env 사용
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

DATABASE_URL = os.getenv("DATABASE_URL")


def load_content(conn, content_id):
    """작품 기본 정보"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT content_id, title, content_type, release_year
            FROM content
            WHERE content_id = %s
            """,
            (content_id,),
        )
        return cur.fetchone()


def load_keywords(conn, content_id):
    """KMDb / TMDb 원본 키워드"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                keyword_id,
                keyword_name AS name,
                source_name AS source
            FROM content_keyword
            WHERE content_id = %s
            ORDER BY keyword_id
            """,
            (content_id,),
        )
        return cur.fetchall()



def load_topics(conn, content_id):
    """토픽 및 추출 근거 조회"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                t.topic_id,
                t.topic_name AS name,
                ct.topic_type,
                ct.evidence,
                ct.evidence_level,
                ct.confidence,
                ct.prompt_version,
                ct.evidence_source
            FROM content_topic ct
            JOIN topic t
                ON ct.topic_id = t.topic_id
            WHERE ct.content_id = %s
            ORDER BY t.topic_id
            """,
            (content_id,),
        )
        return cur.fetchall()



def load_entities(conn, content_id):
    """기존 작품-엔터티 연결"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                e.entity_id,
                e.entity_name AS name,
                e.entity_type,
                ce.link_role,
                ce.fact_status,
                ce.evidence_status,
                ce.next_hop_eligible
            FROM content_entity ce
            JOIN entity e
                ON ce.entity_id = e.entity_id
            WHERE ce.content_id = %s
            ORDER BY e.entity_type, e.entity_id
            """,
            (content_id,),
        )
        return cur.fetchall()


def build_inputs(keywords, topics, entities):
    """
    키워드와 토픽을 탐색 입력으로 구성한다.

    - 동일한 정규화 문자열은 하나로 묶는다.
    - 원본 출처는 모두 보존한다.
    - 기존 엔터티와 이름이 같으면 ID를 연결한다.
    - 의미가 유사하다는 이유만으로 합치지는 않는다.
    """

    inputs = {}

    def normalize(text):
        return " ".join(text.strip().lower().split())

    def add(name, source, metadata=None):
        key = normalize(name)

        if key not in inputs:
            inputs[key] = {
                "name": name,
                "sources": [],
                "entity_ids": [],
            }

        inputs[key]["sources"].append({
            "source": source,
            **(metadata or {}),
        })

    for keyword in keywords:
        add(
            keyword["name"],
            keyword["source"],
            {"keyword_id": keyword["keyword_id"]},
        )

    
    for topic in topics:
        # 원본 키워드 정규화 결과는 중복 입력하지 않음
        if topic["prompt_version"] != "semantic-expansion-v5.2":
            continue

        add(
            topic["name"],
            "llm_topic",
            {
                "topic_id": topic["topic_id"],
                "topic_type": topic["topic_type"],
                "evidence": topic["evidence"],
                "evidence_level": topic["evidence_level"],
                "confidence": topic["confidence"],
                "prompt_version": topic["prompt_version"],
                "evidence_source": topic["evidence_source"],
            },
        )

    # 기존 엔터티는 입력의 중복 여부를 확인하고 ID를 연결
    entity_lookup = {}

    for entity in entities:
        key = normalize(entity["name"])
        entity_lookup.setdefault(key, []).append(entity)

    for key, item in inputs.items():
        for entity in entity_lookup.get(key, []):
            item["entity_ids"].append(entity["entity_id"])

    return list(inputs.values())


def main():
    content_id = 79246

    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL이 설정되지 않았습니다.")

    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
        content = load_content(conn, content_id)

        if content is None:
            raise ValueError(f"작품을 찾을 수 없습니다: {content_id}")

        keywords = load_keywords(conn, content_id)
        topics = load_topics(conn, content_id)
        entities = load_entities(conn, content_id)

    inputs = build_inputs(keywords, topics, entities)

    print("\n=== 토픽 메타데이터 확인 ===")

    from collections import Counter

    print("추출 버전:", dict(Counter(
        t["prompt_version"] for t in topics
    )))
    print("토픽 유형:", dict(Counter(
        t["topic_type"] for t in topics
    )))
    print("근거 수준:", dict(Counter(
        t["evidence_level"] for t in topics
    )))
    print("신뢰도:", dict(Counter(
        t["confidence"] for t in topics
    )))
    print("근거 출처:", dict(Counter(
        t["evidence_source"] for t in topics
    )))

    print("\n=== 원본 키워드에 없는 토픽 ===")

    keyword_names = {
        k["name"].strip().lower() for k in keywords
    }

    for topic in topics:
        if topic["name"].strip().lower() not in keyword_names:
            print({
                "name": topic["name"],
                "type": topic["topic_type"],
                "evidence_level": topic["evidence_level"],
                "confidence": topic["confidence"],
                "prompt_version": topic["prompt_version"],
                "evidence": topic["evidence"],
            })

    print(f"\n작품: {content['title']} ({content_id})")
    print(f"원본 키워드: {len(keywords)}개")
    print(f"LLM 토픽: {len(topics)}개")
    print(f"기존 엔터티 연결: {len(entities)}개")
    print(f"통합 탐색 입력: {len(inputs)}개\n")

    for i, item in enumerate(inputs, 1):
        sources = ", ".join(
            source["source"] for source in item["sources"]
        )

        print(
            f"{i:02d}. {item['name']} "
            f"| 출처: {sources} "
            f"| 엔터티 ID: {item['entity_ids']}"
        )


if __name__ == "__main__":
    main()
