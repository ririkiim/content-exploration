#!/usr/bin/env python3
"""07-2C: Read-only aggregation of 07-2B production pilot JSONL.

Outputs flat evidence-preserving CSVs and an audit summary. No LLM, no database writes,
no automatic acceptance, no inference for unsampled works.
"""
import argparse
import csv
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent if HERE.name == '02_entity' else Path.cwd()
DEFAULT_INPUT = ROOT / 'staging/entity/07_2/pilot_v2_4/normal/07_2b_v2_results.jsonl'
DEFAULT_OUTPUT = ROOT / 'staging/entity/07_2/pilot_v2_4/07_2c'
VERSION = '07_2c_v1'

COLUMNS = {
 'content_senses': ['term','content_id','status','sense_id','sense_label','sense_meaning','interpreted_sense','reason','evidence_field','evidence_quote','quote_found','keyword_in_quote','source_version','prompt_version','model'],
 'candidate_relations': ['term','content_id','status','sense_ids','qid','relation','relation_subtype','relation_reason','interpreted_sense','verdict_reason','evidence_field','evidence_quote','quote_found','source_version','prompt_version','model'],
 'missing_senses': ['term','sense_id','sense_label','sense_meaning','observed_resolved_content_count','observed_content_ids','missing_candidate','source_version','prompt_version','model'],
 'review_queue': ['term','content_id','sense_id','qid','issue_type','priority','details','evidence_field','evidence_quote','source_version'],
 'candidate_rollup': ['term','qid','relation','relation_subtype','supporting_content_count','supporting_content_ids','evidence_overview_count','evidence_other_keywords_count','evidence_title_count','source_version'],
 'sense_catalog': ['term','sense_id','sense_label','sense_meaning','direct_candidate_qids','missing_candidate','resolved_content_count','resolved_content_ids','source_version'],
}


def read_results(path):
    result=[]
    with path.open(encoding='utf-8') as f:
        for lineno, line in enumerate(f,1):
            if not line.strip():
                continue
            try:
                x=json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f'Invalid JSON at line {lineno}: {exc}') from exc
            if x.get('run_type') != 'PRODUCTION':
                raise ValueError(f'Line {lineno}: run_type is not PRODUCTION; evaluation/control results forbidden')
            if x.get('auto_approved') is not False or x.get('response_status') != 'SCHEMA_OK':
                raise ValueError(f'Line {lineno}: not a validated, unapproved result')
            if not isinstance(x.get('result',{}).get('content_verdicts'),list):
                raise ValueError(f'Line {lineno}: missing content_verdicts')
            result.append(x)
    if not result:
        raise ValueError('No results in input')
    terms=[r['term'] for r in result]
    if len(terms)!=len(set(terms)):
        raise ValueError('Duplicate term in source JSONL; resolve before aggregation')
    signatures={(r['version'],r.get('prompt_version'),r['model'],r['input_sha256']) for r in result}
    if len(signatures)!=1:
        raise ValueError('Mixed source versions, prompts, models or input hashes')
    return result


def write_csv(path, keys, records):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=keys,extrasaction='ignore')
        writer.writeheader()
        for record in records:
            writer.writerow({k:json.dumps(v,ensure_ascii=False) if isinstance(v,(list,dict)) else v for k,v in record.items()})


def build(rows):
    out={k:[] for k in COLUMNS}
    totals=Counter()
    relation_counts=Counter()
    evidence_counts=Counter()
    missing_total=0
    for entry in rows:
        term=entry['term']
        result=entry['result']
        senses={x['sense_id']:x for x in result['senses']}
        verdicts=result['content_verdicts']
        quote_map={str(x['content_id']):x for x in entry.get('quote_checks',[])}
        base={'term':term,'source_version':entry['version'],'prompt_version':entry.get('prompt_version',''),'model':entry['model']}
        seen_ids=set()
        per_sense=defaultdict(set)
        rollup=defaultdict(lambda:{'content_ids':set(),'evidence':Counter()})
        for v in verdicts:
            cid=str(v['content_id'])
            if cid in seen_ids:
                raise ValueError(f'Duplicate work in {term}: {cid}')
            seen_ids.add(cid)
            status=v['status']
            if status not in ('RESOLVED','AMBIGUOUS','INSUFFICIENT'):
                raise ValueError(f'Unexpected status {term} {cid}: {status}')
            quote=quote_map.get(cid,{})
            ev=v['evidence_field']
            totals[f'status_{status}']+=1
            evidence_counts[ev]+=1
            if status=='RESOLVED' and not v['sense_ids']:
                raise ValueError(f'RESOLVED with no sense: {term} {cid}')
            if status!='RESOLVED' and (v['sense_ids'] or v['candidate_matches']):
                raise ValueError(f'Unresolved work has assigned senses or candidates: {term} {cid}')
            for sid in v['sense_ids']:
                if sid not in senses:
                    raise ValueError(f'Unknown sense id: {term} {cid} {sid}')
                s=senses[sid]
                per_sense[sid].add(cid)
                out['content_senses'].append({**base,'content_id':cid,'status':status,'sense_id':sid,'sense_label':s['label'],'sense_meaning':s['meaning'],'interpreted_sense':v['interpreted_sense'],'reason':v['reason'],'evidence_field':ev,'evidence_quote':v['evidence_quote'],'quote_found':quote.get('quote_found'),'keyword_in_quote':quote.get('keyword_in_quote')})
            if not v['sense_ids']:
                out['content_senses'].append({**base,'content_id':cid,'status':status,'sense_id':'','sense_label':'','sense_meaning':'','interpreted_sense':v.get('interpreted_sense',''),'reason':v['reason'],'evidence_field':ev,'evidence_quote':v['evidence_quote'],'quote_found':quote.get('quote_found'),'keyword_in_quote':quote.get('keyword_in_quote')})
            if status!='RESOLVED':
                out['review_queue'].append({'term':term,'content_id':cid,'sense_id':'','qid':'','issue_type':status,'priority':'REVIEW','details':v['reason'],'evidence_field':ev,'evidence_quote':v['evidence_quote'],'source_version':entry['version']})
            if quote.get('quote_found') is False:
                out['review_queue'].append({'term':term,'content_id':cid,'sense_id':'','qid':'','issue_type':'QUOTE_MISMATCH','priority':'CHECK','details':'Code-reported quote mismatch','evidence_field':ev,'evidence_quote':v['evidence_quote'],'source_version':entry['version']})
            for m in v['candidate_matches']:
                qid=m['qid']
                if qid not in entry['candidate_qids']:
                    raise ValueError(f'Unexpected candidate QID: {term} {cid} {qid}')
                rel=m['relation']; sub=m['relation_subtype']
                if rel not in ('DIRECT','RELATED_ONLY'):
                    raise ValueError(f'Invalid relation: {rel}')
                if (rel=='DIRECT' and sub!='NONE') or (rel=='RELATED_ONLY' and sub=='NONE'):
                    raise ValueError(f'Inconsistent relation/subtype {term} {cid} {qid}')
                relation_counts[rel]+=1
                out['candidate_relations'].append({**base,'content_id':cid,'status':status,'sense_ids':v['sense_ids'],'qid':qid,'relation':rel,'relation_subtype':sub,'relation_reason':m['reason'],'interpreted_sense':v['interpreted_sense'],'verdict_reason':v['reason'],'evidence_field':ev,'evidence_quote':v['evidence_quote'],'quote_found':quote.get('quote_found')})
                aggregation=rollup[(qid,rel,sub)]
                aggregation['content_ids'].add(cid)
                aggregation['evidence'][ev]+=1
                # RELATED_ONLY stays available for exploration; relationship subtype is not a verified ontology edge.
                if rel=='RELATED_ONLY' and sub in ('ASSOCIATED','PART_OF','HAS_PART'):
                    out['review_queue'].append({'term':term,'content_id':cid,'sense_id':','.join(v['sense_ids']),'qid':qid,'issue_type':'RELATION_SUBTYPE_REVIEW','priority':'OPTIONAL','details':f'{rel}/{sub}: {m["reason"]}','evidence_field':ev,'evidence_quote':v['evidence_quote'],'source_version':entry['version']})
        for sid,s in senses.items():
            obs=sorted(per_sense[sid])
            out['sense_catalog'].append({'term':term,'sense_id':sid,'sense_label':s['label'],'sense_meaning':s['meaning'],'direct_candidate_qids':s['candidate_qids'],'missing_candidate':s['missing_candidate'],'resolved_content_count':len(obs),'resolved_content_ids':obs,'source_version':entry['version']})
            if s['missing_candidate']:
                missing_total+=1
                out['missing_senses'].append({**base,'sense_id':sid,'sense_label':s['label'],'sense_meaning':s['meaning'],'observed_resolved_content_count':len(obs),'observed_content_ids':obs,'missing_candidate':True})
                if not obs:
                    out['review_queue'].append({'term':term,'content_id':'','sense_id':sid,'qid':'','issue_type':'UNOBSERVED_MISSING_SENSE','priority':'REVIEW','details':'Missing sense was not assigned to any RESOLVED sampled work','evidence_field':'','evidence_quote':'','source_version':entry['version']})
        for (qid,rel,sub),agg in rollup.items():
            out['candidate_rollup'].append({'term':term,'qid':qid,'relation':rel,'relation_subtype':sub,'supporting_content_count':len(agg['content_ids']),'supporting_content_ids':sorted(agg['content_ids']),'evidence_overview_count':agg['evidence']['overview'],'evidence_other_keywords_count':agg['evidence']['other_keywords'],'evidence_title_count':agg['evidence']['title'],'source_version':entry['version']})
        totals['content_contexts']+=len(seen_ids)
        totals['terms']+=1
    for k in out:
        out[k].sort(key=lambda x:(str(x.get('term','')),str(x.get('content_id','')),str(x.get('sense_id','')),str(x.get('qid',''))))
    first=rows[0]
    summary={'pipeline_step':'07_2c','version':VERSION,'created_at':datetime.now().astimezone().isoformat(), 'source':{'version':first['version'],'prompt_version':first.get('prompt_version'),'model':first['model'],'input_sha256':first['input_sha256'],'run_type':'PRODUCTION'},'terms_completed':totals['terms'],'sampled_content_contexts':totals['content_contexts'],'status_counts':{s:totals[f'status_{s}'] for s in ('RESOLVED','AMBIGUOUS','INSUFFICIENT')},'relation_verdict_counts':dict(relation_counts),'relation_candidate_rollup_rows':len(out['candidate_rollup']),'missing_sense_rows':missing_total,'missing_senses_without_resolved_example':sum(x['observed_resolved_content_count']==0 for x in out['missing_senses']),'evidence_field_counts':dict(evidence_counts),'review_rows':len(out['review_queue']),'table_rows':{k:len(v) for k,v in out.items()},'notes':['Counts describe sampled (term, content_id) contexts, not total database coverage or new cross-content links.','RELATED_ONLY candidate relationships are preserved without automatic mapping.','PRODUCTION-only input; evaluation controls excluded by rejecting non-production input.','No inference is made for unsampled works.','All outputs are review/staging files; no database writes.']}
    return out,summary


def main():
    p=argparse.ArgumentParser(description='07-2C production JSONL -> audited flat CSVs, read-only')
    p.add_argument('--input',type=Path,default=DEFAULT_INPUT)
    p.add_argument('--output-dir',type=Path,default=DEFAULT_OUTPUT)
    p.add_argument('--expected-terms',type=int,default=40,help='Warning threshold, not a hard failure')
    args=p.parse_args()
    if not args.input.is_file():
        p.error(f'Input not found: {args.input}')
    rows=read_results(args.input)
    tables,summary=build(rows)
    outdir=args.output_dir
    for name,records in tables.items():
        write_csv(outdir/f'07_2c_{name}.csv',COLUMNS[name],records)
    (outdir/'07_2c_summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    print(f'07-2C: {summary["terms_completed"]} terms, {summary["sampled_content_contexts"]} sampled contexts')
    print('Statuses:',summary['status_counts'])
    print('Relations:',summary['relation_verdict_counts'])
    print('Missing senses:',summary['missing_sense_rows'],'(unobserved:',summary['missing_senses_without_resolved_example'],')')
    if summary['terms_completed'] < args.expected_terms:
        print(f'WARNING: only {summary["terms_completed"]}/{args.expected_terms} expected terms; rerun 07-2B failures first for full pilot')
    print('Saved to:',outdir)

if __name__=='__main__':
    main()
