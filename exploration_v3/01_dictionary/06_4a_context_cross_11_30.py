#!/usr/bin/env python3
"""STEP 06-2A: evidence context from original content records (read-only).

Creates a frozen, provenance-aware manifest for all 520 eval pairs.
No inference and no substitute context; missing context is flagged and withheld from API.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'outputs' / 'step06_4_cross_11_30'
MANIFEST = OUT / 'context_manifest.json'
MAX_CONTEXTS = 3
MAX_PLOT_CHARS = 550


def load_env():
    for parent in (ROOT, *ROOT.parents):
        p = parent / '.env'
        if p.exists():
            load_dotenv(p, override=False)
            break
    value = os.getenv('PG_DSN') or os.getenv('DATABASE_URL')
    if not value:
        raise RuntimeError('PG_DSN or DATABASE_URL missing')
    return value


def has_table(cur, qualified):
    cur.execute('SELECT to_regclass(%s)', (qualified,))
    return cur.fetchone()[0] is not None


def cols(cur, schema, table):
    cur.execute('''SELECT column_name FROM information_schema.columns
                   WHERE table_schema=%s AND table_name=%s''', (schema, table))
    return {r[0] for r in cur.fetchall()}


def best(d, paths):
    for path in paths:
        value = d
        for k in path:
            value = value.get(k) if isinstance(value, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def derive_metadata(payload):
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            return None, None
    if not isinstance(payload, dict):
        return None, None
    title = best(payload, [
        ('title',), ('name',), ('original_title',), ('movie_title',),
        ('영화명',), ('제목',), ('title_ko',), ('movieNm',),
        ('raw_payload','title'), ('raw_payload','name'), ('raw_payload','영화명'),
    ])
    overview = best(payload, [
        ('overview',), ('plot',), ('synopsis',), ('description',), ('summary',),
        ('줄거리',), ('내용',), ('plots', 'plot'),
        ('raw_payload','overview'), ('raw_payload','plot'),
        ('raw_payload','줄거리'), ('raw_payload','synopsis'),
    ])
    return title, overview


def get_samples(cur):
    cur.execute('''SELECT 'JC1130_' || LPAD(sample_no::text, 3, '0') AS sample_id,
                          concept_a, concept_b, label_a, label_b
                   FROM dictionary_v2.eval_jina_cross_11_30_sample
                   ORDER BY sample_no''')
    return [dict(sample_id=r[0], concept_a=r[1], concept_b=r[2],
                 label_a=r[3], label_b=r[4]) for r in cur.fetchall()]


def read_contexts(cur, concept_ids):
    if not has_table(cur, 'dictionary_v2.content_term'):
        raise RuntimeError('dictionary_v2.content_term missing')
    if not has_table(cur, 'public.content'):
        raise RuntimeError('public.content missing. Adapt read_contexts to content source map/raw tables; do not invent context.')
    ct = cols(cur, 'dictionary_v2', 'content_term')
    pc = cols(cur, 'public', 'content')
    tc = cols(cur, 'dictionary_v2', 'term_concept')
    required = {'term_id', 'content_id'}
    if not required.issubset(ct):
        raise RuntimeError(f'content_term has no term_id/content_id: {sorted(ct)}')
    if not {'term_id','concept_id'}.issubset(tc):
        raise RuntimeError('term_concept requires term_id/concept_id')
    if 'content_id' not in pc:
        raise RuntimeError(f'public.content requires content_id; found {sorted(pc)}')
    # Prefer original source RAW payload, then fallback to canonical public.content metadata.
    source_expr = 'ct.source_name' if 'source_name' in ct else ('ct.source' if 'source' in ct else "'unknown'")
    map_join = ''
    raw_expr = 'NULL::jsonb'
    if has_table(cur, 'public.content_source_map'):
        cm = cols(cur, 'public', 'content_source_map')
        if {'content_id', 'source_name', 'source_id'}.issubset(cm):
            map_join = (f'''LEFT JOIN public.content_source_map m
                         ON m.content_id=ct.content_id
                        AND m.source_name={source_expr}''')
            raw_candidates = []
            for table, idcol, sourcename, alias in (
                ('raw_kmdb_movie','source_id','kmdb_movie','km'),
                ('raw_tmdb_movie','tmdb_id','tmdb_movie','tm'),
                ('raw_tmdb_tv','tmdb_id','tmdb_tv','tv'),
            ):
                if has_table(cur, 'public.' + table):
                    table_cols = cols(cur, 'public', table)
                    if {idcol, 'raw_payload'}.issubset(table_cols):
                        map_join += (f''' LEFT JOIN public.{table} {alias}
                         ON m.source_name='{sourcename}'
                        AND {alias}.{idcol}::text=m.source_id::text''')
                        raw_candidates.append(f'{alias}.raw_payload::jsonb')
            if raw_candidates:
                raw_expr = 'COALESCE(' + ', '.join(raw_candidates + ['NULL::jsonb']) + ')'
    cur.execute(f'''SELECT tc.concept_id, ct.content_id::text,
                         {source_expr}::text, to_jsonb(c), {raw_expr}
                  FROM dictionary_v2.term_concept tc
                  JOIN dictionary_v2.content_term ct ON ct.term_id=tc.term_id
                  JOIN public.content c ON c.content_id=ct.content_id
                  {map_join}
                  WHERE tc.concept_id = ANY(%s)
                  ORDER BY tc.concept_id, ct.content_id''', (list(concept_ids),))
    collected = {x: [] for x in concept_ids}
    seen = {x: set() for x in concept_ids}
    for cid, content_id, source, row, raw in cur:
        raw_title, raw_plot = derive_metadata(raw)
        content_title, content_plot = derive_metadata(row)
        title = raw_title or content_title
        plot = raw_plot or content_plot
        if not plot or len(plot.strip()) < 25:
            continue
        if content_id in seen[cid]:
            continue
        seen[cid].add(content_id)
        collected[cid].append({
            'content_id': content_id,
            'source': source,
            'title': title or '(title missing)',
            'plot_excerpt': plot[:MAX_PLOT_CHARS],
            'plot_truncated': len(plot) > MAX_PLOT_CHARS,
        })
    # Deterministic, prefer diversity across sources and keep three.
    out = {}
    for cid, items in collected.items():
        items.sort(key=lambda x: (x['source'], x['content_id']))
        selected, sources = [], set()
        for item in items:
            if item['source'] not in sources:
                selected.append(item); sources.add(item['source'])
                if len(selected) == MAX_CONTEXTS: break
        for item in items:
            if len(selected) == MAX_CONTEXTS: break
            if item not in selected: selected.append(item)
        out[cid] = selected
    return out


def build(dsn):
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute('SET TRANSACTION READ ONLY')
            samples = get_samples(cur)
            if len(samples) != 50:
                raise RuntimeError(f'Expected 520 samples, found {len(samples)}')
            ids = {r[k] for r in samples for k in ('concept_a','concept_b')}
            contexts = read_contexts(cur, ids)
    entries = {}
    for row in samples:
        a = contexts[row['concept_a']]
        b = contexts[row['concept_b']]
        entries[row['sample_id']] = {
            'concept_a': row['concept_a'], 'concept_b': row['concept_b'],
            'label_a': row['label_a'], 'label_b': row['label_b'],
            'contexts_a': a, 'contexts_b': b,
            'context_status': 'READY' if a and b else 'MISSING_CONTEXT',
        }
    obj = {
        'context_version':'v2_source_content_v1',
        'max_contexts_per_side':MAX_CONTEXTS,
        'plot_excerpt_length':MAX_PLOT_CHARS,
        'entries':entries,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    if MANIFEST.exists():
        old = json.loads(MANIFEST.read_text(encoding='utf-8'))
        if old != obj:
            raise RuntimeError('Context manifest exists with different data. Do not overwrite mid-experiment; move outputs/step06_2 to a new run folder first.')
    else:
        MANIFEST.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    ready = sum(x['context_status']=='READY' for x in entries.values())
    print(f'Context manifest: {MANIFEST}\nREADY {ready}/50; missing {50-ready}')
    if not ready:
        print('No usable synopsis context found. Inspect raw/content column mapping before running LLM.')


if __name__ == '__main__':
    build(load_env())
