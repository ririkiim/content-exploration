# Prompt case tests for the path generator.

import unittest
from service.rag.tests.run_path_generator import build_request, coverage, CASES

class CasesTest(unittest.TestCase):
    def build(self, paths, normalize=lambda k:k):
        return build_request(paths,normalize,lambda pairs:{p:[7] for p in pairs},lambda pairs:{p:[9,8,9] for p in pairs})
    def test_all_cases(self):
        for name,paths in CASES.items():
            with self.subTest(name=name):
                r=self.build(paths)
                self.assertEqual(len(r['paths']),len(paths))
                for p in r['paths']: self.assertEqual(len(p['hops']),len(p['nodes'])-1)
    def test_bridge(self):
        r=self.build(CASES['single']); self.assertEqual([e['id'] for e in r['paths'][0]['hops'][0]['edge_refs']],[8,9])
    def test_pair_batch(self):
        seen=[]
        build_request(CASES['long-path'],lambda k:k,lambda pairs:(seen.extend(pairs) or {p:[1] for p in pairs}),lambda p:{pair:[8,9] for pair in p})
        self.assertEqual(len(seen),2)
    def test_multiple_paths_rejected(self):
        with self.assertRaises(ValueError): self.build([['content:1','entity:2'],['content:1','entity:3']])
    def test_ten_hops(self):
        nodes=[f'{"content" if i%2==0 else "entity"}:{i+1}' for i in range(11)]
        self.assertEqual(len(self.build([nodes])['paths'][0]['hops']),10)
        with self.assertRaises(ValueError): self.build([nodes+['entity:12']])
    def test_alias_repeat(self):
        with self.assertRaises(ValueError): self.build([['content:1','entity:2','content:3']],lambda k:['content:1','entity:2','content:1'])
    def test_missing(self):
        with self.assertRaises(ValueError): build_request(CASES['single'],lambda k:k,lambda p:{},lambda p:{})
    def test_invalid(self):
        for paths in ([],[['content:1']], [['content:1','entity:2'],['content:3','entity:2']], [['entity:1','entity:2']], [ ['content:1','entity:2'] ]*2):
            with self.subTest(paths=paths), self.assertRaises(ValueError): self.build(paths)
    def test_coverage(self):
        bundle={'context':{'paths':[{'ref':'P1','nodes':['N1','N2','N3'],'relations':['R1','R2']}], 'relations':[{'ref':'R1','facts':[{'ref':'F1'}]},{'ref':'R2','facts':[{'ref':'F2'}]}]}}
        result={'explanation':{'fact_refs':['F1'],'node_refs':['N1','N2']}}
        self.assertEqual(coverage(bundle,result),[{'path':'P1','hops':2,'referenced_hops':1,'nodes':3,'referenced_nodes':2}])
