# Tests for duplicate suppression in the contextual provider.

import unittest
from service.contextual_provider import select_ranked_contextual


def candidate(key, rank=1):
    return {'node': {'node_key': key, 'node_type': key.split(':')[0].upper()}, 'rank': rank}


class DuplicatePolicyTests(unittest.TestCase):
    def test_mixed(self):
        c, t = candidate('concept:c'), candidate('topic:t')
        conflict = {frozenset(('concept:c', 'topic:t'))}
        for order in ([c,t], [t,c]):
            for winner in (c,t):
                self.assertEqual(select_ranked_contextual(order, conflict, {winner['node']['node_key']}, 'content:1'), [winner])
        self.assertEqual(select_ranked_contextual([c,t], conflict, set(), 'content:1'), [c])
        t['rank'] = 2
        self.assertEqual(select_ranked_contextual([t,c], conflict, {'concept:c','topic:t'}, 'content:1'), [c])

    def test_late_replacement_and_cap(self):
        t, c = candidate('topic:t'), candidate('concept:c', 6)
        others = [candidate(f'topic:{i}', i+2) for i in range(6)]
        result = select_ranked_contextual([t,*others,c], {frozenset(('topic:t','concept:c'))}, {'concept:c'}, 'content:1')
        self.assertEqual(result, [c,*others[:5]])

    def test_unrelated_and_same_type(self):
        a,b,t = candidate('concept:a'),candidate('concept:b'),candidate('topic:t')
        self.assertEqual(select_ranked_contextual([a,b,t], {frozenset(('concept:a','concept:b'))}, {'concept:b'}, 'content:1'), [a,t])
        self.assertEqual(select_ranked_contextual([a,b,t], set(), set(), 'concept:root'), [a,t])

if __name__ == '__main__':
    unittest.main()
