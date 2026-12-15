#!/usr/bin/env python3
"""Evidence-aware v2.4 keyword→QID decision CSV. No DB writes."""
import argparse
import csv
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'exploration_v3' / 'staging' / 'entity'
VERSION = 'context_mapping_v2_2'
INITIAL = BASE / '26_mapping_llm_results.csv'
SELECTION = BASE / '27_mapping_selection.csv'
CONTEXT_RESULT = BASE / '28_mapping_context_llm_v2.csv'
FIELDS = ['staging_id','qid','normalized_term','label_ko','label_en','content_df','sample_count','direct_count','related_count','contextual_count','contradicts_count','insufficient_count','total_count','decidable_count','direct_rate','related_rate','conflict_rate','insufficient_rate','decision','reason_codes','application_scope','llm_assessment','llm_summary','prompt_version','model','run_id','source_created_at','decided_at','decision_source', 'selection_status']


def read_csv(path):
    with path.open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def count(row, key):
    try:
        n = int(row[key])
        if n < 0: raise ValueError()
        return n
    except (ValueError, TypeError, KeyError):
        raise ValueError(f'Invalid count {key}={row.get(key)!r}')


def ratio(a, b):
    return a / b if b else 0.0


def decide(d, r, x, i, args):
    total = d+r+x+i
    decidable = d+r+x
    direct_rate = ratio(d, decidable)
    related_rate = ratio(r, decidable)
    conflict_rate = ratio(x, decidable)
    insufficient_rate = ratio(i, total)
    reasons=[]
    # Reject when multiple works consistently contradict a QID; never reject on one work alone.
    if d == 0 and r == 0 and x >= args.min_reject_conflicts and conflict_rate >= args.min_reject_conflict_rate:
        decision='REJECT'; reasons.append('STRONG_CONTRADICTION')
    # Direct evidence is the only positive mapping signal. INSUFFICIENT is not negative evidence.
    # A single unopposed DIRECT is eligible only in the explicitly narrow one-work path.
    elif ((decidable >= args.min_sample and d >= args.min_direct and direct_rate >= args.min_direct_rate
           and conflict_rate <= args.max_conflict_rate
           and (insufficient_rate <= args.max_insufficient_rate or (d >= 2 and r == 0 and x == 0)))
          or (args.allow_single_direct and total == 1 and d == 1 and r == 0 and x == 0 and i == 0)):
        decision='APPROVE'; reasons.append('DIRECT_EVIDENCE')
        if total == 1: reasons.append('SINGLE_DIRECT_EVIDENCE')
        if insufficient_rate > args.max_insufficient_rate: reasons.append('INSUFFICIENT_NOT_CONTRADICTION')
        if x: reasons.append('MINOR_CONTENT_CONFLICT')
        if r: reasons.append('RELATED_EVIDENCE_SEPARATE')
    else:
        decision='HOLD'
        if decidable < args.min_sample: reasons.append('LOW_SAMPLE')
        if d < args.min_direct: reasons.append('LOW_DIRECT_COUNT')
        if d and direct_rate < args.min_direct_rate: reasons.append('LOW_DIRECT_RATE')
        if x and conflict_rate > args.max_conflict_rate: reasons.append('HIGH_CONFLICT_RATE')
        if insufficient_rate > args.max_insufficient_rate: reasons.append('HIGH_INSUFFICIENT')
        if r and not d: reasons.append('RELATED_ONLY_NOT_DIRECT')
        if d and x: reasons.append('MIXED_CONTENT_EVIDENCE')
        if not reasons: reasons.append('REVIEW_REQUIRED')
    return dict(decision=decision, reasons=reasons, total_count=total, decidable_count=decidable,
                direct_rate=direct_rate, related_rate=related_rate, conflict_rate=conflict_rate,
                insufficient_rate=insufficient_rate)


def indexed(rows, label):
    result = {}
    for row in rows:
        key = (row.get('staging_id', '').strip(), row.get('qid', '').strip())
        if not all(key) or key in result:
            raise ValueError(f'Invalid/duplicate {label}: {key}')
        result[key] = row
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--candidates', type=Path, default=BASE / '23_mapping_review.csv')
    p.add_argument('--input', type=Path, default=CONTEXT_RESULT)
    p.add_argument('--initial', type=Path, default=INITIAL)
    p.add_argument('--selection', type=Path, default=SELECTION)
    p.add_argument('--output', type=Path, default=BASE / '29_mapping_decisions_v2_4.csv')
    p.add_argument('--min-sample', type=int, default=2)
    p.add_argument('--min-direct', type=int, default=2)
    p.add_argument('--min-direct-rate', type=float, default=0.50)
    p.add_argument('--max-conflict-rate', type=float, default=0.10)
    p.add_argument('--max-insufficient-rate', type=float, default=0.70)
    p.add_argument('--min-reject-conflicts', type=int, default=2)
    p.add_argument('--min-reject-conflict-rate', type=float, default=0.80)
    p.add_argument('--allow-single-direct', action=argparse.BooleanOptionalAction, default=False)
    p.add_argument('--require-reviewed-type', action='store_true')
    args = p.parse_args()

    if args.min_sample < 1 or args.min_direct < 1 or args.min_reject_conflicts < 1:
        p.error('count thresholds must be >= 1')
    for k in ['min_direct_rate', 'max_conflict_rate', 'max_insufficient_rate', 'min_reject_conflict_rate']:
        if not 0 <= getattr(args, k) <= 1:
            p.error(f'{k} must be 0..1')

    candidates = indexed(read_csv(args.candidates), 'candidate')
    initial = indexed(read_csv(args.initial), 'initial result')
    selection = indexed(read_csv(args.selection), 'selection')
    context = indexed(read_csv(args.input), 'context result')
    if set(selection) != set(candidates):
        raise ValueError('Selection and candidate keys do not match')
    if set(initial) != set(candidates):
        raise ValueError('Initial and candidate keys do not match')

    valid_statuses = {'REUSE_INITIAL', 'PENDING_CONTEXT_LLM', 'DEFERRED'}
    statuses = Counter(row.get('selection_status', '').strip() for row in selection.values())
    if set(statuses) - valid_statuses:
        raise ValueError(f'Unknown selection statuses: {set(statuses) - valid_statuses}')
    unexpected_context = set(context) - {key for key, row in selection.items() if row['selection_status'] == 'PENDING_CONTEXT_LLM'}
    if unexpected_context:
        raise ValueError(f'Unexpected context results: {sorted(unexpected_context)[:5]}')

    out = []
    now = datetime.now(timezone.utc).isoformat()
    for key, candidate in candidates.items():
        sel = selection[key]
        first = initial[key]
        status = sel['selection_status']
        base = dict(
            staging_id=key[0], qid=key[1],
            normalized_term=candidate.get('normalized_term', ''),
            label_ko=candidate.get('label_ko', ''), label_en=candidate.get('label_en', ''),
            content_df=sel.get('content_df', ''), sample_count=sel.get('sample_count', ''),
            selection_status=status, decided_at=now,
        )
        if status == 'DEFERRED':
            base.update(decision='HOLD', reason_codes=json.dumps(['LOW_CONTENT_DF', 'CONTEXT_DEFERRED']),
                        application_scope='REVIEW_REQUIRED', decision_source='DEFERRED',
                        llm_assessment=first.get('decision', ''), llm_summary=first.get('reason', ''),
                        prompt_version=first.get('prompt_version', ''), model=first.get('model', ''))
        elif status == 'REUSE_INITIAL':
            if first.get('status', '').strip().lower() != 'success':
                raise ValueError(f'Initial result not successful: {key}')
            decision = first.get('decision', '').strip().upper()
            if decision not in {'APPROVE', 'HOLD', 'REJECT'}:
                raise ValueError(f'Invalid initial decision: {key}={decision}')
            reasons = ['INITIAL_DECISION_REUSED']
            # Preserve upstream risk alerts instead of treating an LLM approval as a verified mapping.
            if decision == 'APPROVE' and candidate.get('risk_flag', '').strip():
                decision = 'HOLD'
                reasons.append('CANDIDATE_RISK_REVIEW')
            if decision == 'APPROVE' and args.require_reviewed_type and candidate.get('mapping_review', '').strip() != 'TYPE_VERIFIED':
                decision = 'HOLD'
                reasons.append('QID_TYPE_NOT_VERIFIED')
            scope = {'APPROVE': 'CANDIDATE_ONLY', 'HOLD': 'REVIEW_REQUIRED', 'REJECT': 'REJECT_CANDIDATE_ONLY'}[decision]
            base.update(decision=decision, reason_codes=json.dumps(reasons, ensure_ascii=False),
                        application_scope=scope, decision_source='INITIAL_LLM',
                        llm_assessment=first.get('decision', ''), llm_summary=first.get('reason', ''),
                        prompt_version=first.get('prompt_version', ''), model=first.get('model', ''))
        else:
            row = context.get(key)
            if row is None or row.get('error') or row.get('prompt_version') != VERSION:
                reasons = ['CONTEXT_RESULT_MISSING_OR_ERROR']
                if row is not None and row.get('prompt_version') != VERSION:
                    reasons.append('PROMPT_VERSION_MISMATCH')
                base.update(decision='HOLD', reason_codes=json.dumps(reasons),
                            application_scope='REVIEW_REQUIRED', decision_source='CONTEXT_LLM',
                            llm_assessment=(row or {}).get('assessment', ''),
                            llm_summary=(row or {}).get('summary', ''),
                            prompt_version=(row or {}).get('prompt_version', ''),
                            model=(row or {}).get('model', ''))
            else:
                d, r, x, i = (count(row, k) for k in ['direct_count', 'related_count', 'contradicts_count', 'insufficient_count'])
                evidence = json.loads(row.get('work_evidence_json') or '[]')
                if not isinstance(evidence, list) or len(evidence) != d+r+x+i:
                    raise ValueError(f'Evidence length mismatch: {key}')
                verdict_counts = Counter()
                flags = set()
                for item in evidence:
                    if not isinstance(item, dict):
                        raise ValueError(f'Bad evidence item: {key}')
                    verdict_counts[item.get('verdict')] += 1
                    codes = item.get('reason_codes') or []
                    if not isinstance(codes, list):
                        raise ValueError(f'Bad reason_codes: {key}')
                    flags.update(c for c in codes if c in {'MISSING_WORK', 'QUOTE_NOT_IN_INPUT', 'MISSING_QUOTE', 'INVALID_VERDICT'})
                    if item.get('verdict') in {'DIRECT_SUPPORT', 'RELATED_ONLY', 'CONTRADICTS'} and not item.get('evidence_quote'):
                        flags.add('MISSING_QUOTE')
                expected = {'DIRECT_SUPPORT': d, 'RELATED_ONLY': r, 'CONTRADICTS': x, 'INSUFFICIENT': i}
                if any(verdict_counts[k] != v for k, v in expected.items()) or sum(verdict_counts.values()) != sum(expected.values()):
                    raise ValueError(f'Verdict mismatch: {key}')
                result = decide(d, r, x, i, args)
                reasons = result['reasons'] + sorted(flags)
                if flags and result['decision'] == 'APPROVE':
                    result['decision'] = 'HOLD'; reasons.append('EVIDENCE_REVIEW_REQUIRED')
                if candidate.get('risk_flag', '').strip() and result['decision'] == 'APPROVE':
                    result['decision'] = 'HOLD'; reasons.append('CANDIDATE_RISK_REVIEW')
                if args.require_reviewed_type and candidate.get('mapping_review', '').strip() != 'TYPE_VERIFIED' and result['decision'] == 'APPROVE':
                    result['decision'] = 'HOLD'; reasons.append('QID_TYPE_NOT_VERIFIED')
                scope = {'APPROVE': 'CANDIDATE_ONLY', 'REJECT': 'REJECT_CANDIDATE_ONLY', 'HOLD': 'REVIEW_REQUIRED'}[result['decision']]
                base.update(direct_count=d, related_count=r, contextual_count=0,
                            contradicts_count=x, insufficient_count=i,
                            total_count=result['total_count'], decidable_count=result['decidable_count'],
                            direct_rate=round(result['direct_rate'], 4), related_rate=round(result['related_rate'], 4),
                            conflict_rate=round(result['conflict_rate'], 4), insufficient_rate=round(result['insufficient_rate'], 4),
                            decision=result['decision'], reason_codes=json.dumps(list(dict.fromkeys(reasons)), ensure_ascii=False),
                            application_scope=scope, decision_source='CONTEXT_LLM',
                            llm_assessment=row.get('assessment', ''), llm_summary=row.get('summary', ''),
                            prompt_version=row.get('prompt_version', ''), model=row.get('model', ''),
                            run_id=row.get('run_id', ''), source_created_at=row.get('created_at', ''))
        out.append(base)

    if len(out) != len(candidates):
        raise ValueError('Final result count mismatch')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.output.with_name(args.output.name + '.tmp')
    with tmp.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction='raise')
        writer.writeheader()
        writer.writerows(out)
    tmp.replace(args.output)
    counts = Counter(row['decision'] for row in out)
    print(f'Output: {args.output} | total={len(out)} APPROVE={counts["APPROVE"]} HOLD={counts["HOLD"]} REJECT={counts["REJECT"]}')
    print('Sources:', dict(Counter(row['decision_source'] for row in out)))
    for row in out:
        print(f'{row["normalized_term"]} → {row["qid"]} [{row["decision"]}] source={row["decision_source"]} D={row.get("direct_count", "")} R={row.get("related_count", "")} X={row.get("contradicts_count", "")} I={row.get("insufficient_count", "")} {row["reason_codes"]}')


if __name__ == '__main__':
    main()
