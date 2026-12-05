import unittest
from importlib import import_module
from unittest.mock import patch
from service.common.exploration_policy import MAX_HOPS, MAX_PATH_NODES

provider = import_module('structured_relations.migration.07_1_structured_candidates')

class PolicyTests(unittest.TestCase):
    def test_forward_excludes_canonical_other_branch(self):
        with patch('service.common.work_identity.resolve_work_books', return_value={}), patch.object(provider, 'canonical', return_value={23966:120}), patch.object(provider, 'rows', side_effect=[[{'content_id':49640,'content_type':'movie'}], []]) as query:
            self.assertEqual(provider.get_structured_candidates(None, ['content:49640'], visited_node_keys=['entity:23966']), [])
            self.assertEqual(query.call_args.args[2], (49640,[120]))
    def test_reverse_excludes_other_branch(self):
        with patch('service.common.work_identity.resolve_work_books', return_value={}), patch.object(provider, 'canonical', return_value={120:120}), patch.object(provider, 'members', return_value={120:[120,23966]}), patch.object(provider, 'rows', side_effect=[[{'content_id':86292,'content_type':'book'}], [{'entity_type':'PERSON'}], []]) as query:
            self.assertEqual(provider.get_structured_candidates(None, ['entity:120'], visited_node_keys=['content:86292']), [])
            self.assertEqual(query.call_args.args[2], ([120,23966],[86292]))
    def test_path_overlap_is_not_cycle(self):
        with patch('service.common.work_identity.resolve_work_books', return_value={}), patch.object(provider, 'canonical', return_value={}), patch.object(provider, 'rows', side_effect=[[{'content_id':49640,'content_type':'movie'}], []]):
            self.assertEqual(provider.get_structured_candidates(None, ['content:49640'], visited_node_keys=['content:49640']), [])
    def test_repeated_canonical_path_rejected(self):
        with patch('service.common.work_identity.resolve_work_books', return_value={}), patch.object(provider, 'canonical', return_value={120:120,23966:120}):
            with self.assertRaisesRegex(ValueError,'Repeated node'):
                provider.get_structured_candidates(None,['entity:120','content:49640','entity:23966'])
    def test_policy(self):
        self.assertEqual(MAX_PATH_NODES, MAX_HOPS+1)

if __name__ == '__main__': unittest.main()
