"""Offline review only. Produces proposals, never modifies the database."""
import argparse
import csv
import hashlib
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'structured_relations/data/migration/cross_media_persons'
DB = 'content_exploration_shared_20261128'
sys.path.insert(0, str(ROOT))
try:
    from structured_relations.extraction.person.book.title_normalization import compare_titles
except ModuleNotFoundError as exc:
    if exc.name != 'structured_relations':
        raise
    from title_normalization import compare_titles

STRONG = {'exact_title', 'normalized_title'}

def norm(s):
    return ''.join(unicodedata.normalize('NFKC', s or '').casefold().split())

def ids_for(raw):
    out = defaultdict(set)
    invalid = []
    patterns = {'kmdb': r'[0-9]+', 'tmdb': r'[0-9]+', 'kac': r'KAC[0-9A-Z]+', 'isni': r'[0-9]{15}[0-9X]', 'qid': r'Q[0-9]+'}
    for kind, values in raw.items():
        for value in values:
            for part in value.split('|'):
                k, sep, v = part.strip().partition(':')
                if not sep: k, v = kind, k
                k, v = k.lower(), v.strip().upper()
                if k == 'isni': v = v.replace(' ', '').replace('-', '')
                if k not in patterns or not re.fullmatch(patterns[k], v):
                    invalid.append(f'{k}:{v}')
                else: out[k].add(v)
    return out, invalid

def serial(ids): return {k: sorted(v) for k,v in sorted(ids.items()) if v}

def conflicts(a,b):
    return {k:sorted(a.get(k,set()) | b.get(k,set())) for k in a.keys() | b.keys() if len(a.get(k,set()) | b.get(k,set())) > 1}

def review(row):
    a, bad_a = ids_for(row['book_ids']); b, bad_b = ids_for(row['screen_ids'])
    auth, bad_c = ids_for(row['book_verified_authority'])
    for k,v in auth.items(): a[k].update(v)
    clash = conflicts(a,b)
    books = [x for x in row['books'] if x['link_role']=='author' and x['fact_status']=='verified' and x['evidence_status']=='checked']
    screen = {x['content_entity_id']:x for x in row['screen'] if x['link_role']=='original_author' and x['fact_status']!='rejected' and x['evidence_status']!='insufficient'}
    matches=[]
    def match(s, title, basis, credit=None):
        if not title: return
        for book in books:
            method=compare_titles(title,book['title'])
            if method in STRONG | {'series_title','partial_title'}:
                matches.append(dict(screen_content_id=s['content_id'],screen_relation_id=s['content_entity_id'],screen_title=s['title'],book_content_id=book['content_id'],book_relation_id=book['content_entity_id'],book_title=book['title'],compared_title=title,basis=basis,method=method,credit_id=credit))
    for s in screen.values(): match(s,s['title'],'screen_title')
    for h in row['original_credit_hints']:
        c=h['credit']; s=screen.get(c['content_entity_id'])
        if not s or h['flags'] or c['source_name']!='kmdb' or c['credit_role']!='original_author' or h['screen_content_id']!=s['content_id']: continue
        if c['person_id'] and c['person_id'] not in b.get('kmdb',set()): continue
        if norm(c['person_name']) != norm(row['book_name']): continue
        if c['original_parse_status']=='parsed': match(s,c['original_title'],'parsed_original_title',c['credit_id'])
    parsed=any(m['basis']=='parsed_original_title' and m['method'] in STRONG for m in matches)
    direct=any(m['basis']=='screen_title' and m['method'] in STRONG for m in matches)
    shared={k:sorted(v & b.get(k,set())) for k,v in a.items() if v & b.get(k,set())}
    reasons=[]
    if clash: reasons.append('identifier_conflict')
    if bad_a or bad_b or bad_c: reasons.append('invalid_identifier')
    if not books or not auth.get('kac'): reasons.append('missing_verified_book_authority')
    if reasons: tier='HOLD'
    elif parsed and norm(row['book_name'])==norm(row['screen_name']): tier='STRONG_REVIEW'
    elif direct or shared: tier='PRIORITY_REVIEW'
    elif screen: tier='ORIGINAL_AUTHOR_REVIEW'
    else: tier='NAME_ONLY_HOLD'
    return dict(book_person_id=row['book_person_id'],screen_person_id=row['screen_person_id'],book_name=row['book_name'],screen_name=row['screen_name'],book_members=row['book_members'],screen_members=row['screen_members'],book_ids=serial(a),screen_ids=serial(b),shared_ids=shared,identifier_conflicts=clash,invalid_identifiers=bad_a+bad_b+bad_c,book_verified_authority=serial(auth),tier=tier,reasons=reasons,title_matches=matches,verified_book_count=len(books),screen_relation_count=len(row['screen']),original_author_count=len(screen),screen_titles=sorted({x['title'] for x in screen.values()}),decision='PENDING')

def main():
    p=argparse.ArgumentParser(); p.add_argument('--input-dir',type=Path,default=BASE); p.add_argument('--output-dir',type=Path); p.add_argument('--decisions',type=Path); args=p.parse_args()
    src=args.input_dir/'05_1_candidates.jsonl'; raw=src.read_bytes(); digest=hashlib.sha256(raw).hexdigest()
    rows=[json.loads(l) for l in raw.decode('utf-8-sig').splitlines() if l.strip()]
    summary=json.loads((args.input_dir/'05_1_summary.json').read_text(encoding='utf-8-sig'))
    if summary['database']!=DB or len(rows)!=summary['candidate_pairs']: raise ValueError('Input summary mismatch')
    pairs={(r['book_person_id'],r['screen_person_id']):review(r) for r in rows}
    if len(pairs)!=len(rows): raise ValueError('Duplicate pairs')
    out=args.output_dir or args.input_dir; out.mkdir(parents=True,exist_ok=True)
    approved=[]
    if args.decisions:
        seen=set(); groups=defaultdict(lambda:defaultdict(set)); owners={}
        with args.decisions.open(encoding='utf-8-sig',newline='') as f:
            for d in csv.DictReader(f):
                key=(int(d['book_person_id']),int(d['screen_person_id']))
                if key not in pairs or key in seen or d['input_sha256']!=digest: raise ValueError(f'Invalid decision: {key}')
                seen.add(key); r=pairs[key]; decision=d['decision'].strip().upper()
                if decision not in {'PENDING','APPROVE','REJECT','HOLD'}: raise ValueError(f'Invalid decision: {key}')
                r['decision']=decision
                if decision!='APPROVE': continue
                if r['tier'] in {'HOLD','NAME_ONLY_HOLD'} or not d['review_note'].strip(): raise ValueError(f'Blocked or undocumented approval: {key}')
                book,screen=key
                if book==screen or (screen in owners and owners[screen]!=book): raise ValueError(f'Conflicting owner: {key}')
                owners[screen]=book
                for field in ('book_ids','screen_ids'):
                    for k,v in r[field].items(): groups[book][k].update(v)
                approved.append({**r,'review_note':d['review_note'].strip(),'input_sha256':digest,'canonical_entity_id':book,'merge_entity_id':screen})
        if set(owners)&set(groups): raise ValueError('Canonical chain or cycle in approvals')
        for book,ids in groups.items():
            if any(len(v)>1 for v in ids.values()): raise ValueError(f'Group identifier conflict: {book}')
    ordered=sorted(pairs.values(),key=lambda r:({'STRONG_REVIEW':0,'PRIORITY_REVIEW':1,'ORIGINAL_AUTHOR_REVIEW':2,'HOLD':3,'NAME_ONLY_HOLD':4}[r['tier']],r['book_person_id'],r['screen_person_id']))
    for name,items in [('05_2_review.jsonl',ordered),('05_2_approved.jsonl',approved)]:
        (out/name).write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in items),encoding='utf-8')
    fields=['book_person_id','screen_person_id','book_name','screen_name','tier','decision','review_note','input_sha256','identifier_conflicts','screen_titles','title_matches']
    with (out/'05_2_review.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=fields); w.writeheader()
        for r in ordered:
            x={k:r.get(k,'') for k in fields}; x['input_sha256']=digest
            for k in ('identifier_conflicts','screen_titles','title_matches'): x[k]=json.dumps(x[k],ensure_ascii=False)
            w.writerow(x)
    result=dict(database=DB,input_sha256=digest,candidate_pairs=len(rows),tiers=dict(Counter(r['tier'] for r in ordered)),approved=len(approved),http_requests=0,database_writes=0)
    (out/'05_2_summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8'); print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=='__main__': main()
