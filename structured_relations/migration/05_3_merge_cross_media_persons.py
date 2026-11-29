"""Apply only the seven reviewed cross-media PERSON mappings; no API calls."""
import argparse
import hashlib
import json
import os
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'structured_relations/data/migration/cross_media_persons'
DB = 'content_exploration_shared_20261128'
DIGEST = '700e147b3275e87e1ad4b8b2bc84dd6fef8e360128ea9c3bc8a3a9db2b53bff5'
EXPECTED = {3311:186,25724:317,49374:54719,6817:143,26161:177,6940:357,3322:54723}

def require(ok, msg):
    if not ok: raise RuntimeError(msg)

def norm(s): return ''.join(unicodedata.normalize('NFKC', s or '').casefold().split())

def add(ids, kind, value):
    for part in value.split('|'):
        k, sep, v = part.strip().partition(':')
        if not sep: k,v=kind,k
        k=k.lower(); v=v.strip().upper()
        if k=='isni': v=v.replace(' ','').replace('-','')
        patterns={'kmdb':r'[0-9]+','tmdb':r'[0-9]+','kac':r'KAC[0-9A-Z]+','isni':r'[0-9]{15}[0-9X]','qid':r'Q[0-9]+'}
        require(k in patterns and re.fullmatch(patterns[k],v),f'Invalid identifier {k}:{v}')
        ids[k].add(v)

def serial(ids): return {k:sorted(v) for k,v in ids.items() if v}

def load(base):
    raw=(base/'05_1_candidates.jsonl').read_bytes()
    require(hashlib.sha256(raw).hexdigest()==DIGEST,'Candidate input changed')
    summary=json.loads((base/'05_2_summary.json').read_text(encoding='utf-8-sig'))
    require(summary['database']==DB and summary['input_sha256']==DIGEST and summary['approved']==7,'Approval summary mismatch')
    rows=[json.loads(l) for l in (base/'05_2_approved.jsonl').read_text(encoding='utf-8-sig').splitlines() if l.strip()]
    require(len(rows)==7 and {r['merge_entity_id']:r['canonical_entity_id'] for r in rows}==EXPECTED,'Unexpected approval set')
    for r in rows:
        require(r['decision']=='APPROVE' and r['input_sha256']==DIGEST and r['book_person_id']==r['canonical_entity_id'] and r['screen_person_id']==r['merge_entity_id'] and r['review_note'].strip() and not r['identifier_conflicts'] and not r['invalid_identifiers'],'Invalid approval')
    return rows

def main():
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.conninfo import make_conninfo
    from dotenv import load_dotenv
    p=argparse.ArgumentParser(); p.add_argument('--input-dir',type=Path,default=BASE)
    g=p.add_mutually_exclusive_group(); g.add_argument('--apply',action='store_true'); g.add_argument('--test-apply',action='store_true'); g.add_argument('--dry-run',action='store_true'); args=p.parse_args()
    rows=load(args.input_dir); load_dotenv(ROOT/'.env')
    conn=psycopg.connect(make_conninfo(os.environ['DATABASE_URL'],dbname=DB),row_factory=dict_row)
    report={'database':DB,'input_sha256':DIGEST,'pairs':[],'http_requests':0}
    try:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'+(' READ ONLY' if not (args.apply or args.test_apply) else ''))
        conn.execute("SET LOCAL lock_timeout='10s'")
        if args.apply or args.test_apply:
            conn.execute('LOCK TABLE public.entity, public.entity_alias, public.screen_person_identity_map, public.content, public.content_entity, public.content_entity_evidence, public.kmdb_credit, public.content_source_map, public.entity_relation IN SHARE ROW EXCLUSIVE MODE')
        def q(sql,params=()): return conn.execute(sql,params).fetchall()
        require(q('SELECT current_database() AS db')[0]['db']==DB,'Wrong database')
        entities={r['entity_id']:r for r in q('SELECT entity_id,entity_name,entity_type,wikidata_qid,canonical_entity_id FROM public.entity')}
        def validate_graph(es):
            for i,e in es.items():
                parent=e['canonical_entity_id']
                if parent is not None:
                    t=es.get(parent); require(parent!=i and t and t['canonical_entity_id'] is None and t['entity_type']==e['entity_type'],f'Invalid canonical graph: {i}')
        validate_graph(entities)
        all_ids=list(EXPECTED)+list(EXPECTED.values()); ids=defaultdict(lambda:defaultdict(set)); authority=defaultdict(lambda:defaultdict(set))
        for i in all_ids:
            e=entities[i]
            if e['wikidata_qid']: add(ids[i],'qid',e['wikidata_qid'])
        for a in q("SELECT entity_id,source_ref FROM public.entity_alias WHERE entity_id=ANY(%s) AND status IN ('verified','proposed')",(all_ids,)):
            ref=a['source_ref'] or ''; m=re.match(r'^(KAC|ISNI|KMDB|TMDB):',ref,re.I)
            if m: add(ids[a['entity_id']],m[1].lower(),ref)
        for a in q('SELECT entity_id,kmdb_person_id,tmdb_person_id FROM public.screen_person_identity_map WHERE entity_id=ANY(%s)',(all_ids,)):
            for k in ('kmdb','tmdb'):
                if a[k+'_person_id']: add(ids[a['entity_id']],k,a[k+'_person_id'])
        for a in q("""SELECT ce.entity_id,ev.evidence_location FROM public.content_entity ce JOIN public.content_entity_evidence ev USING(content_entity_id) JOIN public.content c USING(content_id) WHERE ce.entity_id=ANY(%s) AND c.content_type='book' AND c.merge_status='ACTIVE' AND ce.link_role='author' AND ce.fact_status='verified' AND ce.evidence_status='checked' AND ev.evidence_type='metadata' AND ev.source_name='nlk_lod'""",(all_ids,)):
            loc=a['evidence_location'] or {}
            for field,k in [('kac_ids','kac'),('isni','isni')]:
                vs=loc.get(field) or []; vs=[vs] if isinstance(vs,str) else vs
                for v in vs: add(authority[a['entity_id']],k,v); add(ids[a['entity_id']],k,v)
        pending=[]
        for r in rows:
            b,s=r['canonical_entity_id'],r['merge_entity_id']; be,se=entities[b],entities[s]
            require(be['entity_type']==se['entity_type']=='PERSON' and be['canonical_entity_id'] is None and se['canonical_entity_id'] in (None,b),'Root changed')
            require(be['entity_name']==r['book_name'] and se['entity_name']==r['screen_name'] and norm(be['entity_name'])==norm(se['entity_name']),'Name changed')
            members={i for i,e in entities.items() if e['canonical_entity_id'] in (b,s)}
            require(members==({s} if se['canonical_entity_id']==b else set()) and r['book_members']==[b] and r['screen_members']==[s],f'Membership changed: {b},{s}')
            require(serial(ids[b])==r['book_ids'] and serial(ids[s])==r['screen_ids'] and serial(authority[b])==r['book_verified_authority'] and authority[b]['kac'],f'Identifier evidence changed: {b},{s}')
            require(all(len(ids[b].get(k,set())|ids[s].get(k,set()))<=1 for k in ids[b].keys()|ids[s].keys()),'Identifier conflict')
            matches=[m for m in r['title_matches'] if m['method'] in ('exact_title','normalized_title')]
            require(matches,'No strong title match')
            for m in matches:
                rels={x['content_entity_id']:x for x in q('SELECT ce.*,c.title,c.content_type,c.merge_status FROM public.content_entity ce JOIN public.content c USING(content_id) WHERE ce.content_entity_id=ANY(%s)',([m['book_relation_id'],m['screen_relation_id']],))}
                br=rels[m['book_relation_id']]; sr=rels[m['screen_relation_id']]
                require(br['entity_id']==b and sr['entity_id']==s and br['content_id']==m['book_content_id'] and sr['content_id']==m['screen_content_id'] and br['title']==m['book_title'] and sr['title']==m['screen_title'] and br['merge_status']==sr['merge_status']=='ACTIVE','Relation changed')
                require(br['content_type']=='book' and br['link_role']=='author' and br['fact_status']=='verified' and br['evidence_status']=='checked' and sr['content_type'] in ('movie','tv') and sr['link_role']=='original_author' and sr['fact_status']!='rejected' and sr['evidence_status']!='insufficient','Relation status changed')
                if m['basis']=='parsed_original_title':
                    cr=q("""SELECT k.* FROM public.kmdb_credit k JOIN public.content_entity_evidence ev ON ev.evidence_location #>> '{credit,credit_id}'=k.credit_id::text WHERE k.credit_id=%s AND ev.content_entity_id=%s AND ev.source_name='kmdb' AND ev.evidence_type='metadata'""",(m['credit_id'],sr['content_entity_id']))
                    require(cr and all(x['link_role']=='original_author' and x['original_parse_status']=='parsed' and x['original_title']==m['compared_title'] and norm(x['person_name'])==norm(se['entity_name']) and (not x['person_id'] or x['person_id'] in ids[s]['kmdb']) for x in cr),'Credit changed')
                else: require(m['basis']=='screen_title' and sr['title']==m['compared_title'],'Title basis changed')
                require(norm(m['compared_title'])==norm(br['title']),'Title mismatch')
            # Do not introduce duplicate canonical content-role edges or entity-relation edges.
            require(not q('SELECT 1 FROM public.content_entity a JOIN public.content_entity z ON a.content_id=z.content_id AND a.link_role=z.link_role WHERE a.entity_id=%s AND z.entity_id=%s LIMIT 1',(b,s)),f'Canonical content-role duplicate: {b},{s}')
            action='UNCHANGED' if se['canonical_entity_id']==b else 'UPDATE'
            if action=='UPDATE': pending.append((s,b))
            report['pairs'].append({'source':s,'target':b,'name':be['entity_name'],'action':action,'review_note':r['review_note']})
        # Compare projected graph edges with current graph; existing duplicates are not modified.
        edges=q('SELECT from_entity_id,to_entity_id,relation_type FROM public.entity_relation')
        def edge_counts(project):
            from collections import Counter
            def root(i):
                x=entities[i]['canonical_entity_id'] or i
                return EXPECTED.get(x,x) if project else x
            return Counter((root(e['from_entity_id']),root(e['to_entity_id']),e['relation_type']) for e in edges)
        before,after=edge_counts(False),edge_counts(True)
        require(not any(n>before[k] and (n>1 or k[0]==k[1]) for k,n in after.items()),'Projected entity relation duplicate/self-loop')
        if args.apply or args.test_apply:
            for s,b in pending:
                require(conn.execute('UPDATE public.entity SET canonical_entity_id=%s WHERE entity_id=%s AND canonical_entity_id IS NULL',(b,s)).rowcount==1,'Update count mismatch')
            actual={x['original_entity_id']:x['canonical_entity_id'] for x in q('SELECT original_entity_id,canonical_entity_id FROM serving_v1.entity_map WHERE original_entity_id=ANY(%s)',(all_ids,))}
            require(all(actual.get(s)==b and actual.get(b)==b for s,b in EXPECTED.items()),'Serving map mismatch')
            for s,b in pending: entities[s]['canonical_entity_id']=b
            validate_graph(entities)
        report.update(planned_updates=len(pending),unchanged=7-len(pending),result='committed' if args.apply else 'test_rollback' if args.test_apply else 'dry_run_completed')
        if args.apply: conn.commit()
        else: conn.rollback()
    except BaseException:
        conn.rollback(); raise
    finally: conn.close()
    mode='apply' if args.apply else 'test_apply' if args.test_apply else 'dry_run'
    (args.input_dir/f'05_3_{mode}_summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))

if __name__=='__main__': main()
