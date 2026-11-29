"""Read-only cross-media PERSON candidate inventory. No network requests."""
import csv
import json
import os
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.conninfo import make_conninfo
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'structured_relations/data/migration/cross_media_persons'
DB = 'content_exploration_shared_20261128'


def norm(s):
    return ''.join(unicodedata.normalize('NFKC', s or '').casefold().split())


def main():
    load_dotenv(ROOT / '.env')
    conninfo = make_conninfo(os.environ['DATABASE_URL'], dbname=DB)
    with psycopg.connect(conninfo, row_factory=dict_row) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        def query(sql):
            return conn.execute(sql).fetchall()
        people = {r['entity_id']: r for r in query("SELECT entity_id,entity_name,entity_type,wikidata_qid,canonical_entity_id FROM public.entity")}
        roots = {}
        for i, p in people.items():
            root = p['canonical_entity_id'] if p['canonical_entity_id'] is not None else i
            q = people.get(root)
            if not q or q['canonical_entity_id'] is not None or q['entity_type'] != p['entity_type']:
                raise RuntimeError(f'Invalid canonical structure: {i}')
            if p['entity_type'] == 'PERSON': roots[i] = root
        profiles = defaultdict(lambda: {'names':set(), 'ids':defaultdict(set), 'members':[], 'books':[], 'screen':[]})
        for i, root in roots.items():
            p = people[i]; a = profiles[root]; a['members'].append(i); a['names'].add(norm(p['entity_name']))
            if p['wikidata_qid']: a['ids']['qid'].add(p['wikidata_qid'])
        for r in query("SELECT a.entity_id,a.alias_text,a.source_ref,a.status FROM public.entity_alias a JOIN public.entity e USING(entity_id) WHERE e.entity_type='PERSON' AND a.status IN ('verified','proposed')"):
            a = profiles[roots[r['entity_id']]]; a['names'].add(norm(r['alias_text']))
            m = re.fullmatch(r'(KAC|ISNI|KMDB|TMDB):(.+)', r['source_ref'] or '', re.I)
            if m: a['ids'][m[1].lower()].add(m[2].strip().upper())
        for r in query('SELECT entity_id,kmdb_person_id,tmdb_person_id FROM public.screen_person_identity_map'):
            a = profiles[roots[r['entity_id']]]
            for k in ('kmdb','tmdb'):
                if r[k+'_person_id']: a['ids'][k].add(r[k+'_person_id'])
        for r in query("""SELECT ce.content_entity_id,ce.entity_id,ce.content_id,c.title,c.content_type,ce.link_role,ce.fact_status,ce.evidence_status FROM public.content_entity ce JOIN public.content c USING(content_id) JOIN public.entity e USING(entity_id) WHERE e.entity_type='PERSON' AND c.merge_status='ACTIVE' AND ce.fact_status<>'rejected' AND ((c.content_type='book' AND ce.link_role='author') OR (c.content_type IN ('movie','tv') AND ce.link_role IN ('original_author','cast','director','screenwriter')))"""):
            profiles[roots[r['entity_id']]]['books' if r['content_type']=='book' else 'screen'].append(r)
        names=defaultdict(set); ids=defaultdict(set)
        for i,a in profiles.items():
            if a['screen']:
                for n in a['names']-{''}: names[n].add(i)
                for k,vs in a['ids'].items():
                    for v in vs: ids[k,v].add(i)
        pairs=[]
        for b,a in profiles.items():
            if not a['books']: continue
            matches=set()
            for n in a['names']-{''}: matches.update(names[n])
            for k,vs in a['ids'].items():
                for v in vs: matches.update(ids[k,v])
            for s in sorted(matches-{b}): pairs.append((b,s))
        wanted={r['content_entity_id'] for _,s in pairs for r in profiles[s]['screen'] if r['link_role']=='original_author'}
        credits=defaultdict(list)
        if wanted:
            for r in conn.execute("""SELECT ev.content_entity_id,ev.source_name,ev.source_ref,ev.evidence_location,k.credit_id,k.person_id,k.person_name,k.original_title,k.original_type,k.original_parse_status,k.raw_staff_etc,k.kmdb_id,k.link_role AS credit_role FROM public.content_entity_evidence ev LEFT JOIN public.kmdb_credit k ON k.credit_id=CASE WHEN ev.evidence_location #>> '{credit,credit_id}' ~ '^[0-9]{1,18}$' THEN (ev.evidence_location #>> '{credit,credit_id}')::bigint END WHERE ev.content_entity_id=ANY(%s) AND ev.evidence_type='metadata'""", (list(wanted),)).fetchall(): credits[r['content_entity_id']].append(r)
        # Keep authority evidence separate from alias-derived identifiers.
        authority=defaultdict(lambda: defaultdict(set))
        for r in query("""SELECT ce.entity_id,ev.evidence_location FROM public.content_entity ce JOIN public.content_entity_evidence ev USING(content_entity_id) JOIN public.content c USING(content_id) WHERE c.content_type='book' AND ce.link_role='author' AND ce.fact_status='verified' AND ce.evidence_status='checked' AND ev.evidence_type='metadata' AND ev.source_name='nlk_lod'"""):
            if r['entity_id'] not in roots: continue
            loc=r['evidence_location'] or {}
            if not isinstance(loc,dict): continue
            for field,k in [('kac_ids','kac'),('isni','isni')]:
                vs=loc.get(field) or []
                if isinstance(vs,str): vs=[vs]
                for v in vs:
                    if isinstance(v,str) and v.strip(): authority[roots[r['entity_id']]][k].add(v.strip())
        rows=[]
        for b,s in pairs:
            a,z=profiles[b],profiles[s]
            shared={k:sorted(v & z['ids'].get(k,set())) for k,v in a['ids'].items() if v & z['ids'].get(k,set())}
            conflicts={k:[sorted(v),sorted(z['ids'][k])] for k,v in a['ids'].items() if v and z['ids'].get(k) and len(v|z['ids'][k])>1}
            book_titles={norm(r['title']) for r in a['books'] if r['fact_status']=='verified' and r['evidence_status']=='checked'}
            hints=[]
            for r in z['screen']:
                for cr in credits[r['content_entity_id']]:
                    if cr['credit_id'] is None: continue
                    flags=[]
                    if norm(cr['person_name']) not in z['names']: flags.append('credit_name_mismatch')
                    if cr['credit_role']!='original_author': flags.append('credit_role_mismatch')
                    if cr['person_id'] and cr['person_id'] not in z['ids'].get('kmdb',set()): flags.append('credit_person_id_not_in_profile')
                    hints.append({'screen_content_id':r['content_id'],'credit':cr,'flags':flags,'parsed_title_exact':bool(cr['original_title'] and norm(cr['original_title']) in book_titles),'movie_title_exact':norm(r['title']) in book_titles})
            rows.append({'book_person_id':b,'screen_person_id':s,'book_name':people[b]['entity_name'],'screen_name':people[s]['entity_name'],'book_members':sorted(a['members']),'screen_members':sorted(z['members']),'shared_names':sorted((a['names']&z['names'])-{''}),'shared_ids':shared,'identifier_conflicts':conflicts,'book_ids':{k:sorted(v) for k,v in a['ids'].items()},'screen_ids':{k:sorted(v) for k,v in z['ids'].items()},'book_verified_authority':{k:sorted(v) for k,v in authority[b].items()},'books':a['books'],'screen':z['screen'],'original_credit_hints':hints,'decision':'REVIEW','priority':0 if conflicts else 1 if shared else 2 if any(h['parsed_title_exact'] and not h['flags'] for h in hints) else 3 if any(r['link_role']=='original_author' for r in z['screen']) else 4})
    rows.sort(key=lambda r:(r['priority'],r['book_person_id'],r['screen_person_id']))
    OUT.mkdir(parents=True,exist_ok=True)
    with (OUT/'05_1_candidates.jsonl').open('w',encoding='utf-8') as f:
        for r in rows: f.write(json.dumps(r,ensure_ascii=False,default=str)+'\n')
    fields=['book_person_id','screen_person_id','book_name','screen_name','priority','decision','shared_ids','identifier_conflicts','book_verified_authority','screen_titles','book_titles','original_titles']
    with (OUT/'05_1_review.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=fields); w.writeheader()
        for r in rows:
            x={k:r[k] for k in fields if k in r}; x.update(screen_titles=' | '.join(sorted({v['title'] for v in r['screen']})),book_titles=' | '.join(sorted({v['title'] for v in r['books']})),original_titles=' | '.join(sorted({v['credit']['original_title'] for v in r['original_credit_hints'] if v['credit']['original_title']})))
            w.writerow(x)
    summary={'database':DB,'candidate_pairs':len(rows),'book_people':sum(bool(a['books']) for a in profiles.values()),'priority_counts':{str(i):sum(r['priority']==i for r in rows) for i in range(5)},'auto_merge':0,'http_requests':0}
    (OUT/'05_1_summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(summary,ensure_ascii=False,indent=2))

if __name__=='__main__': main()
