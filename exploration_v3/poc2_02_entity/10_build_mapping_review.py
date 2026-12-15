"""Build keyword→QID review for all cache-matched candidates (no LLM/DB writes).

Default output is separate from the 141-row sample. Use --scope selected for
reproducing the relation-selected sample, or --scope related for all relation edges.
"""
import argparse
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'exploration_v3/staging/entity'
FIELDS = [
    'staging_id','qid','normalized_term','label_ko','label_en',
    'description_ko','description_en','p31_types','match_evidence',
    'risk_flag','candidate_status','sample_types','roles','relation_count',
    'relation_keys','edge_flags','mapping_review','review_notes'
]


def load(path):
    if not path.exists():
        raise FileNotFoundError(path)
    with path.open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def key_sort(k):
    sid, qid = k
    return (0, int(sid), qid) if sid.isdigit() else (1, sid, qid)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--scope', choices=['full','related','selected'], default='full',
                   help='full=all 03 candidates; related=all 12 edge candidates; selected=22 reviewed relation sample')
    p.add_argument('--candidates', type=Path, default=BASE/'03_wikidata_candidates.csv')
    p.add_argument('--edges', type=Path, default=BASE/'12_strict_relation_term_pairs.csv')
    p.add_argument('--reviews', type=Path, default=BASE/'22_relation_review_sample.csv')
    p.add_argument('--output', type=Path, default=BASE/'23_mapping_review_full.csv')
    p.add_argument('--dry-run', action='store_true')
    args = p.parse_args()

    candidates = load(args.candidates)
    lookup = {}
    for c in candidates:
        k = (c['staging_id'], c['qid'])
        if k in lookup:
            raise ValueError(f'Duplicate candidate key: {k}')
        lookup[k] = c
    if not lookup:
        raise ValueError('No candidates in input')

    info = defaultdict(lambda: {'relations': set(), 'roles': set(), 'flags': set(), 'sample_types': set()})
    stats = Counter()
    if args.scope != 'full':
        edges = load(args.edges)
        review_type = {}
        selected = None
        if args.scope == 'selected':
            reviews = load(args.reviews)
            review_type = {(r['source_qid'], r['property'], r['target_qid']): r.get('sample_type','') for r in reviews}
            selected = set(review_type)
        for edge in edges:
            for e in json.loads(edge.get('evidence') or '[]'):
                rel = (e['source_qid'], e['property'], e['target_qid'])
                stats['evidence_total'] += 1
                if selected is not None and rel not in selected:
                    continue
                stats['evidence_used'] += 1
                for side in ('source','target'):
                    k = (edge[f'{side}_staging_id'], e[f'{side}_qid'])
                    if k not in lookup:
                        raise ValueError(f'Missing candidate for relation evidence: {k}')
                    d = info[k]
                    d['relations'].add(rel)
                    d['roles'].add(side)
                    if edge.get('flags'):
                        d['flags'].update(x for x in edge['flags'].split('|') if x)
                    if review_type.get(rel):
                        d['sample_types'].add(review_type[rel])
        keys = sorted(info, key=key_sort)
    else:
        keys = sorted(lookup, key=key_sort)

    rows = []
    for k in keys:
        c = lookup[k]
        d = info[k] if args.scope != 'full' else None
        row = {name: c.get(name, '') for name in FIELDS}
        row['candidate_status'] = c.get('status', '')
        row.update({
            'sample_types': '|'.join(sorted(d['sample_types'])) if d else '',
            'roles': '|'.join(sorted(d['roles'])) if d else '',
            'relation_count': len(d['relations']) if d else 0,
            'relation_keys': json.dumps([list(r) for r in sorted(d['relations'])], ensure_ascii=False) if d else '[]',
            'edge_flags': '|'.join(sorted(d['flags'])) if d else '',
            'mapping_review': '', 'review_notes': '',
        })
        rows.append(row)

    status_counts = Counter(r['candidate_status'] for r in rows)
    risk_counts = Counter(flag for r in rows for flag in r['risk_flag'].split('|') if flag)
    print(f'Scope: {args.scope}')
    print(f'All cache-matched candidate keys: {len(lookup):,}')
    print(f'Output candidate keys: {len(rows):,}')
    print(f'Distinct keywords in output: {len({r["staging_id"] for r in rows}):,}')
    print('Candidate statuses:', dict(status_counts))
    print('Risk flags:', dict(risk_counts))
    if args.scope == 'full':
        print('Note: relation metadata intentionally blank in full scope; candidates are NOT approved mappings.')
    if args.dry_run:
        print('DRY RUN: no output written')
        return
    if args.output.resolve() == (BASE/'23_mapping_review.csv').resolve():
        raise ValueError('Refusing to overwrite original 23_mapping_review.csv; choose a new output')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    print('Saved:', args.output)

if __name__ == '__main__':
    main()
