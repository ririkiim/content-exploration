"""Read-only post-migration audit; no refresh, no writes to PostgreSQL."""
import hashlib
import json
import os
from pathlib import Path
from collections import Counter
import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
DB = 'content_exploration_shared_20261128'
RULE = 'original-author-revalidation-v3'
FIELDS = ('fact_status', 'evidence_status', 'next_hop_eligible')
TARGET = ('proposed', 'insufficient', False)
EXPECTED_HASH = '33ef3c27d969aa322c645c3367ae1454ffb81625407a9a970d7c5dad38a9d648'

def status(row):
    return tuple(row[k] for k in FIELDS)

def main():
    load_dotenv(ROOT.parent / '.env')
    if not os.getenv('DATABASE_URL') or os.getenv('INTEGRATED_DATABASE_NAME') != DB:
        raise RuntimeError('Check DATABASE_URL and INTEGRATED_DATABASE_NAME')
    plan = json.loads((ROOT / 'data/migration/08_original_author/plan.json').read_text(encoding='utf-8'))
    rows = plan['rows']
    digest = hashlib.sha256(json.dumps([rows, plan['dependent_review']], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if digest != EXPECTED_HASH or plan['plan_hash'] != digest:
        raise RuntimeError('Applied plan missing or changed; do not rerun 08')
    expected = {r['rid']: r for r in rows}
    counts = Counter(r['reason'] for r in rows)
    if len(expected) != len(rows) or counts != {'insufficient_source_work':2305,'review_tmdb_source_work':249,'supported_original_work':142}:
        raise RuntimeError('Unexpected plan composition')
    ids = list(expected)
    pending = [r['rid'] for r in rows if r['reason']=='review_tmdb_source_work']
    issues = []
    def issue(rid, reason):
        issues.append({'rid':rid,'reason':reason})
    with psycopg.connect(os.environ['DATABASE_URL'], dbname=DB, row_factory=dict_row, autocommit=True) as conn:
        with conn.transaction():
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            conn.execute('SET LOCAL max_parallel_workers_per_gather = 0')
            if conn.execute('SELECT current_database() AS db').fetchone()['db'] != DB:
                raise RuntimeError('Wrong database')
            actual = {r['content_entity_id']:r for r in conn.execute('''SELECT ce.content_entity_id,ce.content_id,ce.link_role,ce.fact_status,ce.evidence_status,ce.next_hop_eligible,COALESCE(e.canonical_entity_id,e.entity_id) AS canonical_id FROM public.content_entity ce JOIN public.entity e USING(entity_id) WHERE ce.content_entity_id=ANY(%s::bigint[])''',(ids,))}
            serving = {}
            for r in conn.execute('''SELECT content_entity_id,canonical_entity_id,fact_status,evidence_status,next_hop_eligible FROM serving_v1.content_entity WHERE content_entity_id=ANY(%s::bigint[])''',(ids,)):
                rid=r['content_entity_id']
                if rid in serving: issue(rid,'duplicate_serving_row')
                serving[rid]=r
            logs = {}
            for r in conn.execute('''SELECT content_entity_id,field_name,old_value,new_value,run_id FROM public.content_entity_status_log WHERE rule_id=%s AND content_entity_id=ANY(%s::bigint[])''',(RULE,ids)):
                logs.setdefault(r['content_entity_id'],[]).append(r)
            for rid,p in expected.items():
                changed=p['reason']=='insufficient_source_work'
                want=TARGET if changed else tuple(p['before'])
                a=actual.get(rid); s=serving.get(rid)
                if not a or status(a)!=want or a['content_id']!=p['content_id'] or a['canonical_id']!=p['canonical_id'] or a['link_role']!='original_author': issue(rid,'public_mismatch')
                if not s or status(s)!=want or s['canonical_entity_id']!=p['canonical_id']: issue(rid,'serving_mismatch')
                if changed:
                    val=lambda v:str(v).lower() if isinstance(v,bool) else v
                    want_logs={(f,val(o),val(n)) for f,o,n in zip(FIELDS,p['before'],TARGET) if o!=n}
                    got=logs.get(rid,[])
                    if len(got)!=len(want_logs) or {(l['field_name'],l['old_value'],l['new_value']) for l in got}!=want_logs: issue(rid,'status_log_mismatch')
                elif logs.get(rid): issue(rid,'unexpected_status_log')
            # Inspect stored RAG metadata rather than recomputing the materialized view.
            content_ids=sorted({p['content_id'] for p in rows})
            rag=[]
            for r in conn.execute('''SELECT content_id,metadata->'entities' AS entities FROM serving_v1.rag_document WHERE content_id=ANY(%s::bigint[])''',(content_ids,)):
                rag.append(r)
            # Export actual metadata shape for independent consumer verification.
            # No assumptions about JSON keys or duplicate canonical role records.
            rag_ids={r['content_id'] for r in rag}
            for cid in set(content_ids)-rag_ids: issue(None,f'missing_rag_content:{cid}')
            evidence=list(conn.execute('''SELECT ev.* FROM public.content_entity_evidence ev WHERE ev.content_entity_id=ANY(%s::bigint[]) ORDER BY ev.content_entity_id,ev.evidence_id''',(pending,)))
            # Related original works and their author edges are candidate evidence only.
            related=list(conn.execute('''SELECT ce.content_id,ce.content_entity_id,ce.link_role,ce.fact_status,ce.evidence_status,ce.next_hop_eligible,e.entity_name,COALESCE(e.canonical_entity_id,e.entity_id) AS canonical_id FROM public.content_entity ce JOIN public.entity e USING(entity_id) WHERE ce.content_id=ANY(%s::bigint[]) AND ce.link_role IN ('original_story','original_author') ORDER BY ce.content_id,ce.content_entity_id''',(sorted({expected[i]['content_id'] for i in pending}),)))
            work_ids=sorted({r['canonical_id'] for r in related if r['link_role']=='original_story'})
            written=list(conn.execute('''SELECT er.*,COALESCE(f.canonical_entity_id,f.entity_id) AS canonical_work_id,COALESCE(t.canonical_entity_id,t.entity_id) AS canonical_author_id FROM public.entity_relation er JOIN public.entity f ON f.entity_id=er.from_entity_id JOIN public.entity t ON t.entity_id=er.to_entity_id WHERE er.relation_type='WRITTEN_BY' AND COALESCE(f.canonical_entity_id,f.entity_id)=ANY(%s::bigint[])''',(work_ids,))) if work_ids else []
            details=list(conn.execute('''SELECT content_id,to_jsonb(c) AS content FROM public.content c WHERE content_id=ANY(%s::bigint[])''',(sorted({expected[i]['content_id'] for i in pending}),)))
    out=ROOT/'data/migration/09_original_author_validation'
    out.mkdir(parents=True,exist_ok=True)
    report={'plan_hash':digest,'counts':dict(counts),'issues':issues,'rag_content_count':len(rag),'pending_evidence_count':len(evidence),'related_relation_count':len(related),'written_by_count':len(written),'rag_semantic_validation':'pending offline inspection'}
    (out/'audit.json').write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
    (out/'review_bundle.json').write_text(json.dumps({'audit':report,'pending':[expected[i] for i in pending],'evidence':evidence,'related':related,'written_by':written,'content':details,'rag':rag},ensure_ascii=False,default=str),encoding='utf-8')
    print(json.dumps({**report,'issues':issues[:20],'issue_count':len(issues)},ensure_ascii=False,indent=2))
    print('[DONE] read-only audit' if not issues else '[WARN] audit discrepancies; inspect report')
    if issues: raise SystemExit(1)

if __name__=='__main__': main()
