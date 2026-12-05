"""Provider-local nested pools and bounded replacement, without database access."""
from itertools import combinations
from collections import Counter
from math import fsum
from .candidate_selection import select_candidates
from .personalized_ranking import rerank_candidates


def validate_level(level):
    if type(level) is not int or not 0 <= level <= 3:
        raise ValueError('Personalization level must be an integer from 0 to 3')
    return level


# Initial UI-05 quality floors on the structured provider raw score scale.
# Genre has a lower base by design; cast requires more than its bare base.
QUALITY_FLOORS = {'cast': .70, 'director': .78, 'screenwriter': .70,
                  'original_author': .66, 'original_story': .92, 'original_work': .92,
                  'author': .86, 'represents_work': .92, 'genre': .46}


def passes_quality(candidate):
    role = candidate['score']['features']['primary_role']
    floor = QUALITY_FLOORS.get(role)
    if role == 'genre' and candidate['node'].get('kind') == 'content':
        floor = .44
    return floor is None or candidate['score']['base'] >= floor


def prepare_pool(candidates, level):
    validate_level(level)
    neutral = [c for c in rerank_candidates(candidates, {}, {}) if passes_quality(c)]
    for c in neutral:
        c['diversity_group'] = (c.get('diversity_group') or c['score']['features']['primary_role']).strip().lower()
    baseline = select_candidates(neutral, score_field='base')
    keys = {c['node']['key'] for c in baseline}
    extras = [c for c in neutral if c['node']['key'] not in keys]
    return baseline, (baseline + extras)[:3 + level]


def select_with_strength(baseline, ranked, level):
    validate_level(level)
    keys = {c['node']['key'] for c in baseline}
    target = len(baseline)
    if not target:
        return []
    by_key = {c['node']['key']: c for c in ranked}
    if len(by_key) != len(ranked) or not keys <= by_key.keys() or len(ranked) > 3 + level:
        raise ValueError('Invalid nested pool')
    original = [by_key[c['node']['key']] for c in baseline]
    def total(cs, field):
        return fsum(c['score'][field] for c in cs)
    def group_count(cs):
        return len({c['diversity_group'] for c in cs})
    floor = min(2, group_count(baseline))
    best = original
    best_value = (total(original, 'ranking'), target)
    for combo in combinations(ranked, target):
        retained = sum(c['node']['key'] in keys for c in combo)
        if target-retained > level or group_count(combo) < floor:
            continue
        if sum(c['node'].get('entity_type') == 'WORK' for c in combo) > 1:
            continue
        # Do not replace merely because a different neutral combination scores higher.
        if retained < target and total(combo, 'personalization') <= total(original, 'personalization') + 1e-12:
            continue
        value = (total(combo, 'ranking'), retained)
        if value[0] > best_value[0] + 1e-12 or (abs(value[0]-best_value[0]) <= 1e-12 and value[1] > best_value[1]):
            best, best_value = list(combo), value
    # Preserve the baseline display order if no replacement occurred at level zero.
    if level and any(c['score']['personalization'] != 0 for c in ranked):
        best = sorted(best, key=lambda c: (-c['score']['ranking'], -c['score']['base'], c['node']['key']))
    from copy import deepcopy
    out = deepcopy(best)
    for i, c in enumerate(out, 1):
        c['selection'] = {'rank': i, 'baseline_member': c['node']['key'] in keys, 'personalization_level': level}
    return out


def selection_metrics(baseline, selected):
    keys = {c['node']['key'] for c in baseline}
    retained = sum(c['node']['key'] in keys for c in selected)
    groups = Counter(c['diversity_group'] for c in selected)
    return {'baseline_count': len(baseline), 'retained_count': retained,
            'replacement_count': len(selected)-retained,
            'direction_count': len(groups),
            'content_type_count': len({c['node']['content_type'] for c in selected if c['node'].get('content_type')}),
            'max_group_share': max(groups.values())/len(selected) if selected else None,
            'baseline_retention': retained/len(baseline) if baseline else None,
            'mean_base_score': fsum(c['score']['base'] for c in selected)/len(selected) if selected else None}
