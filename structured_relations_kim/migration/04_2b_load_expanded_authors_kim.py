"""Load the frozen 04_1 full-scope result; no network calls or new entities.
Default dry-run. --test-apply rolls back (identity sequences can advance).
Run before canonical merges. All-or-nothing; unexpected partial loads are held.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from collections import Counter

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'structured_relations_kim/data/migration/author_expansion'
RUN = '9844bdd283c442c08edc38e8f5810642'
POLICY = 'book-author-expansion-v1'
DB = 'content_exploration'
SOURCE = 'nlk_lod'
GROUP = 'book-author-expansion-v1'


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def key(row):
    return (row['content_id'], row['canonical_entity_id'])


def read_rows(path):
    with path.open(encoding='utf-8') as f:
        return [json.loads(line) for line in f if line.strip()]


def stable(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def evidence_signature(item):
    # Query origins change from new_api to expansion_cache on replay.
    return stable({k: v for k, v in item.items() if k not in ('query_sources', 'used_new_api')})


def validate_bundle(folder):
    summary = json.loads((folder / '04_1_summary.json').read_text(encoding='utf-8'))
    require(summary['run_id'] == RUN and summary['policy_version'] == POLICY, 'Unexpected source run/policy')
    require(summary['integrated_database'] == DB and summary['scope'] == 'full' and summary['stage'] == 'isbn', 'Wrong source scope')
    require(all(summary.get(x) is True for x in ('completed', 'all_selected_candidates_processed', 'candidate_classification_complete', 'eligible_for_load_scope')), 'Incomplete classification')
    verified, review, candidates = [read_rows(folder / f'04_1_{x}.jsonl') for x in ('verified_relations', 'review', 'candidates')]
    for rows in (verified, review, candidates):
        require(all(r['run_id'] == RUN and r['policy_version'] == POLICY for r in rows), 'Mixed source runs')
        require(len({key(r) for r in rows}) == len(rows), 'Duplicate canonical pair')
    require((len(verified), len(review), len(candidates)) == (1401, 1191, 2592), 'Unexpected counts')
    require(set(map(key, verified)).isdisjoint(map(key, review)), 'Verified/review overlap')
    require(set(map(key, verified + review)) == set(map(key, candidates)), 'Classification mismatch')
    require(Counter(r['match_method'] for r in verified) == {'isbn_direct': 1401}, 'Unexpected methods')
    held = [
        r for r in verified
        if r['lookup']['isbn']['state'] != 'complete'
    ]

    require(len(held) == 1, 'Unexpected incomplete ISBN count')

    print(
        'HOLD_INCOMPLETE_ISBN:',
        [key(r) for r in held],
        flush=True,
    )

    verified = [
        r for r in verified
        if r['lookup']['isbn']['state'] == 'complete'
    ]

    require(len(verified) == 1400, 'Unexpected load count')

    for r in verified:
        require(r['link_role'] == 'author' and r['evidence'] and r['kac_ids'], f'Invalid relation {key(r)}')
        require(r['lookup']['isbn']['state'] == 'complete', f'Incomplete ISBN {key(r)}')
        if r['match_method'] == 'authority_title':
            require(r['lookup']['title']['state'] == 'complete', f'Incomplete title {key(r)}')
        for e in r['evidence']:
            require(e['match_method'] == r['match_method'] and e['creator_directions'] and e['local_role_occurrences'] and e['query_sources'], f'Incomplete evidence {key(r)}')
            require(e['authority_uri'] in {'http://lod.nl.go.kr/resource/' + k for k in r['kac_ids']}, f'Authority mismatch {key(r)}')
            require({'http://lod.nl.go.kr/ontology/Book', 'http://lod.nl.go.kr/ontology/OfflineMaterial'} <= set(e['rdf_types']) and 'http://lod.nl.go.kr/ontology/OnlineMaterial' not in e['rdf_types'], f'Nonpaper {key(r)}')
            if r['match_method'] == 'isbn_direct':
                require(e['matched_isbns'] and e['matched_book_edition_ids'], f'Missing ISBN proof {key(r)}')
            else:
                require(e['title_match'] in ('exact_title', 'normalized_title'), f'Weak title {key(r)}')
    return verified


def payloads(rows):
    result = []
    for r in rows:
        for e in r['evidence']:
            payload = {**e, 'policy_version': POLICY, 'run_id': RUN, 'content_id': r['content_id'], 'canonical_entity_id': r['canonical_entity_id'], 'kac_ids': r['kac_ids'], 'isni': r['isni'], 'author_name': r['entity_name']}
            digest = hashlib.sha256(stable(payload).encode()).hexdigest()
            result.append((*key(r), 'author-expansion:' + digest, r['match_method'], payload))
    require(len({(x[0], x[1], x[2]) for x in result}) == len(result), 'Duplicate evidence payload')
    return result


def replay(rows):
    path = Path(__file__).with_name('04_1_expand_existing_authors.py')
    spec = importlib.util.spec_from_file_location('author_expansion_replay', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    db, relations, eligible, members, aliases, evidence, editions, occurrences = mod.load_database()
    require(db == DB, 'Replay DB mismatch')
    cache = mod.LodCache(BASE / '04_1_query_cache.jsonl', fetch=False)
    profiles = mod.build_profiles(eligible, members, aliases, evidence, editions, cache)
    candidates, _ = mod.build_candidates(profiles, relations, editions, occurrences, set(profiles))
    verified, _ = mod.verify_candidates(cache, candidates, profiles, 'isbn', relations)
    require(cache.requests == 0, 'Unexpected API request')
    fresh = {key(r): r for r in verified}
    issues = []
    upgrades = []
    for r in rows:
        f = fresh.get(key(r))
        identity_ok = f is not None and all(f[x] == r[x] for x in ('entity_name', 'kac_ids', 'isni'))
        if identity_ok and f['match_method'] == r['match_method'] and sorted(map(evidence_signature, f['evidence'])) == sorted(map(evidence_signature, r['evidence'])):
            continue
        # Keep the frozen payload for deterministic reruns. Accept only a
        # stronger replay that corroborates the same original bibliography.
        if identity_ok and r['match_method'] == 'authority_title' and f['match_method'] == 'isbn_direct' and f['evidence'] and f['lookup']['isbn']['state'] == 'complete':
            old = {(e['book_uri'], e['authority_uri']) for e in r['evidence']}
            if all((e['book_uri'], e['authority_uri']) in old and e['matched_isbns'] and e['matched_book_edition_ids'] for e in f['evidence']):
                upgrades.append(key(r))
                continue
        issues.append(key(r))
    require(not issues, f'Offline replay mismatch ({len(issues)}): {issues[:20]}')
    print(f'Corroborated ISBN upgrades (frozen evidence retained): {upgrades}', flush=True)
    return len(verified)


def main():
    import psycopg
    from psycopg.conninfo import make_conninfo
    from psycopg.types.json import Jsonb
    from dotenv import load_dotenv
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--apply', action='store_true')
    modes.add_argument('--test-apply', action='store_true')
    modes.add_argument('--dry-run', action='store_true')
    parser.add_argument('--input-dir', type=Path, default=BASE / 'reviewed_v4/fetch/isbn')
    args = parser.parse_args()
    rows = validate_bundle(args.input_dir)
    evidence = payloads(rows)
    load_dotenv(ROOT / '.env')
    require(os.getenv('INTEGRATED_DATABASE_NAME') == DB and os.getenv('DATABASE_URL'), 'Wrong database configuration')
    with psycopg.connect(make_conninfo(os.environ['DATABASE_URL'], dbname=DB), connect_timeout=8) as conn:
        require(conn.execute('SELECT current_database()').fetchone()[0] == DB, 'Wrong database')
        conn.execute("SET LOCAL lock_timeout = '10s'")
        # Freeze source rows while the separate read-only replay connection reads them.
        conn.execute('''LOCK TABLE public.content, public.book_edition, public.entity,
            public.entity_alias, public.content_entity, public.content_entity_evidence,
            book_ingestion.edition_state, book_ingestion.book_author_occurrence_v2,
            book_ingestion.book_author_name_candidate_v2 IN SHARE ROW EXCLUSIVE MODE''')
        conn.execute('CREATE TEMP TABLE load_pairs (content_id bigint, entity_id bigint, PRIMARY KEY(content_id,entity_id)) ON COMMIT DROP')
        conn.execute('CREATE TEMP TABLE load_evidence (content_id bigint, entity_id bigint, source_ref text, method text, payload jsonb, PRIMARY KEY(content_id,entity_id,source_ref)) ON COMMIT DROP')
        with conn.cursor() as cur:
            with cur.copy('COPY load_pairs FROM STDIN') as cp:
                for r in rows: cp.write_row(key(r))
            with cur.copy('COPY load_evidence FROM STDIN') as cp:
                for a,b,c,d,e in evidence: cp.write_row((a,b,c,d,Jsonb(e)))
        invalid = conn.execute('''SELECT count(*) FROM load_pairs p LEFT JOIN serving_v1.content c USING(content_id)
            LEFT JOIN public.entity e ON e.entity_id=p.entity_id
            WHERE c.content_type IS DISTINCT FROM 'book' OR e.entity_type IS DISTINCT FROM 'PERSON' OR e.canonical_entity_id IS NOT NULL''').fetchone()[0]
        require(invalid == 0, f'Invalid active book or canonical PERSON: {invalid}')
        existing = conn.execute('''SELECT count(*) FROM load_pairs p JOIN public.content_entity ce ON ce.content_id=p.content_id AND ce.link_role='author'
            JOIN public.entity e ON e.entity_id=ce.entity_id AND COALESCE(e.canonical_entity_id,e.entity_id)=p.entity_id''').fetchone()[0]
        require(existing in (0,len(rows)), f'Unexpected partial/duplicate existing relations: {existing}')
        def validate_loaded():
            count = conn.execute('''SELECT count(*) FROM load_pairs p JOIN public.content_entity ce USING(content_id,entity_id)
                WHERE ce.link_role='author' AND ce.fact_status='verified' AND ce.evidence_status='checked'
                AND ce.next_hop_eligible AND ce.relation_basis='source_fact' AND ce.policy_version=%s''', (POLICY,)).fetchone()[0]
            require(count == len(rows), 'Relation validation failed')
            count = conn.execute('''SELECT count(*) FROM load_evidence s JOIN public.content_entity ce USING(content_id,entity_id)
                JOIN public.content_entity_evidence ev ON ev.content_entity_id=ce.content_entity_id
                WHERE ce.link_role='author' AND ev.evidence_type='metadata' AND ev.source_name=%s AND ev.source_group=%s
                AND ev.source_ref=s.source_ref AND ev.evidence_location=s.payload AND ev.evidence_text=s.method AND ev.quote_valid IS NULL''', (SOURCE,GROUP)).fetchone()[0]
            require(count == len(evidence), 'Evidence validation failed')
            count = conn.execute('''SELECT count(*) FROM load_pairs p JOIN serving_v1.content_entity s ON s.content_id=p.content_id AND s.canonical_entity_id=p.entity_id
                WHERE s.link_role='author' AND s.traversal_eligible AND s.fact_status='verified' AND s.evidence_status='checked' ''').fetchone()[0]
            require(count == len(rows), 'Serving view validation failed')
        if existing:
            validate_loaded()
            result = 'unchanged'
        else:
            replay_count = replay(rows)
            print(f'Offline replay passed: {len(rows)} frozen relations; total replay verified={replay_count}; HTTP=0', flush=True)
            if args.apply or args.test_apply:
                conn.execute('''INSERT INTO public.content_entity(content_id,entity_id,link_role,fact_status,evidence_status,relation_basis,next_hop_eligible,policy_version)
                    SELECT content_id,entity_id,'author','verified','checked','source_fact',true,%s FROM load_pairs''', (POLICY,))
                conn.execute('''INSERT INTO public.content_entity_evidence(content_entity_id,evidence_type,source_name,source_group,source_ref,evidence_text,evidence_location,quote_valid)
                    SELECT ce.content_entity_id,'metadata',%s,%s,s.source_ref,s.method,s.payload,NULL
                    FROM load_evidence s JOIN public.content_entity ce USING(content_id,entity_id) WHERE ce.link_role='author' ''', (SOURCE,GROUP))
                validate_loaded()
                result = 'committed' if args.apply else 'test_rolled_back'
            else:
                result = 'dry_run_completed'
        if args.apply: conn.commit()
        else: conn.rollback()
    print(json.dumps({'source_run':RUN,'relations':len(rows),'evidence':len(evidence),'existing':existing,'result':result},ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
