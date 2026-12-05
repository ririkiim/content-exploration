"""Conservative original-author audit. Run beside migration 06.
Default read-only; apply requires explicit approval of the dry-run plan hash.
"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
from collections import Counter

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('status06', HERE / '06_update_structured_relation_status.py')
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
RULE = 'original-author-revalidation-v3'
TARGET = ('proposed', 'insufficient', False)
OUT = HERE.parent / 'data' / 'migration' / '08_original_author'


def classify(plan, r):
    # Use actual credit identity and source-work title, not role overlap.
    if plan.check_original_author(r):
        return 'supported_original_work'
    if plan.check_parsed_screen_author(r):
        return 'supported_parsed_credit'
    tmdb = False
    unknown = False
    for ev in plan.evidence[r['content_entity_id']]:
        group, source = ev['source_group'], ev['source_name']
        if group == base.SCREEN and source == 'tmdb':
            tmdb = True
        elif not (source == 'kmdb' and group in (base.SCREEN, base.ORIGINAL)):
            unknown = True
    if unknown:
        return 'review_other_evidence'
    if tmdb:
        return 'review_tmdb_source_work'
    return 'insufficient_source_work'


def make_plan(p):
    rows = []
    for rid, r in sorted(p.rows.items()):
        if r['link_role'] != 'original_author' or r['content_type'] not in ('movie', 'tv'):
            continue
        if r['fact_status'] == 'rejected' or not (base.verified(r) or r['next_hop_eligible']):
            continue
        reason = classify(p, r)
        if reason == 'insufficient_source_work':
            if p.manual[rid]:
                reason = 'review_manual_override'
            elif r['relation_basis'] != 'source_fact' or r['entity_type'] != 'PERSON':
                reason = 'review_unexpected_relation'
        rows.append(dict(rid=rid, content_id=r['content_id'], title=r['content_title'], entity=r['entity_name'], canonical_id=p.root(r['entity_id']), before=base.status(r), reason=reason))
    return rows


def dependencies(p, changes):
    affected = {x['content_id'] for x in changes}
    refs = {f"kmdb_credit:{cid}" for x in changes for ev in p.evidence[x['rid']] for loc in [base.obj(ev['evidence_location'])] for cid in [base.integer(loc.get('credit_id') or base.obj(loc.get('credit')).get('credit_id'))] if cid is not None}
    result = []
    for rid,r in p.rows.items():
        if r['link_role'] == 'represents_work' and base.verified(r):
            if any(base.integer(base.obj(ev['evidence_location']).get('kmdb_content_id')) in affected for ev in p.evidence[rid]):
                result.append({'table':'content_entity','id':rid,'role':'represents_work'})
    for rid,r in p.written.items():
        if base.verified(r):
            try: values=json.loads(r['source_ref'] or '[]')
            except (ValueError,TypeError): values=[]
            if isinstance(values,list) and any(isinstance(v,str) and v in refs for v in values):
                result.append({'table':'entity_relation','id':rid,'role':'WRITTEN_BY'})
    return result


def apply(p, changes):
    conn=p.conn
    conn.execute("SELECT set_config('app.status_fn','on',true)")
    for x in changes:
        rid=x['rid']
        cur=conn.execute('''UPDATE public.content_entity SET fact_status=%s,evidence_status=%s,next_hop_eligible=%s,updated_at=now()
          WHERE content_entity_id=%s AND link_role='original_author' AND fact_status=%s AND evidence_status=%s AND next_hop_eligible=%s''', (*TARGET,rid,*x['before']))
        if cur.rowcount != 1: raise RuntimeError(f'Changed row: {rid}')
        for field,old,new in zip(base.FIELDS,x['before'],TARGET):
            if old == new: continue
            val=lambda v: str(v).lower() if isinstance(v,bool) else v
            conn.execute('''INSERT INTO public.content_entity_status_log(content_entity_id,field_name,old_value,new_value,rule_id,run_id,decided_by,details) VALUES (%s,%s,%s,%s,%s,%s,'rule',%s::jsonb)''',(rid,field,val(old),val(new),RULE,p.run_id,json.dumps(x,ensure_ascii=False)))
        actual=conn.execute('SELECT fact_status,evidence_status,next_hop_eligible FROM serving_v1.content_entity WHERE content_entity_id=%s',(rid,)).fetchall()
        if len(actual)!=1 or base.status(actual[0])!=TARGET: raise RuntimeError(f'Serving verification failed: {rid}')
    conn.execute("SELECT set_config('app.status_fn','',true)")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--plan-hash')
    parser.add_argument('--allow-pending-tmdb', action='store_true', help='Explicitly leave TMDb review rows unchanged')
    args=parser.parse_args()
    if args.apply and not args.plan_hash: parser.error('--apply requires --plan-hash')
    if not base.DATABASE_URL or base.os.getenv('INTEGRATED_DATABASE_NAME')!=base.DB_NAME: raise RuntimeError('Check .env and INTEGRATED_DATABASE_NAME')
    with base.psycopg.connect(base.DATABASE_URL,dbname=base.DB_NAME,row_factory=base.dict_row,autocommit=True) as conn:
        with conn.transaction():
            if args.apply:
                conn.execute("SET LOCAL lock_timeout='15s'")
                conn.execute('LOCK TABLE public.content_entity,public.content_entity_status_log,public.entity_relation IN SHARE ROW EXCLUSIVE MODE')
                conn.execute('LOCK TABLE public.entity,public.content,public.content_entity_evidence,public.screen_person_identity_map,public.kmdb_credit,public.content_source_map,public.book_edition IN SHARE MODE')
            else: conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            p=base.Plan(conn)
            p.validate_function()
            # Include non-metadata evidence: unknown sources must not be silently discarded.
            for ev in conn.execute("SELECT ev.* FROM public.content_entity_evidence ev JOIN public.content_entity ce USING(content_entity_id) WHERE ce.link_role='original_author' AND ev.evidence_type <> 'metadata'"):
                p.evidence[ev['content_entity_id']].append(ev)
            rows=make_plan(p)
            changes=[x for x in rows if x['reason']=='insufficient_source_work']
            deps=dependencies(p,changes)
            digest=hashlib.sha256(json.dumps([rows,deps],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
            review_evidence = [{'row': x, 'evidence': p.evidence[x['rid']]} for x in rows if x['reason'].startswith('review_')]
            pending=[x for x in rows if x['reason']=='review_tmdb_source_work']
            blockers=[x for x in rows if x['reason'].startswith('review_') and x['reason']!='review_tmdb_source_work']
            report={'plan_hash':digest,'change_count':len(changes),'pending_tmdb_count':len(pending),'blocking_review_count':len(blockers),'counts':dict(Counter(x['reason'] for x in rows)),'dependent_review':deps,'rows':rows}
            OUT.mkdir(parents=True,exist_ok=True)
            (OUT/'review_evidence.json').write_text(json.dumps(review_evidence,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
            (OUT/'plan.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps({k:v for k,v in report.items() if k!='rows'},ensure_ascii=False,indent=2))
            if args.apply:
                if digest!=args.plan_hash: raise RuntimeError('Plan changed; run dry-run again')
                if deps or blockers: raise RuntimeError('Dependencies or unexpected review items; apply blocked')
                if pending and not args.allow_pending_tmdb: raise RuntimeError('Pending TMDb rows require --allow-pending-tmdb')
                apply(p,changes)
                if changes: conn.execute('REFRESH MATERIALIZED VIEW serving_v1.rag_document')
                for x in pending:
                    actual=conn.execute('SELECT fact_status,evidence_status,next_hop_eligible FROM public.content_entity WHERE content_entity_id=%s',(x['rid'],)).fetchone()
                    if actual is None or tuple(base.status(actual))!=tuple(x['before']): raise RuntimeError(f"Pending TMDb row changed: {x['rid']}")
                print(f'[INFO] Updated {len(changes)} rows; retained {len(pending)} pending TMDb rows')
    print('[DONE]', 'committed' if args.apply else 'read-only audit')

if __name__=='__main__': main()
