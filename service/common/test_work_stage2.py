# Tests for stage-2 work identity behaviour in the structured provider.

import unittest
from unittest.mock import Mock, patch
from service.common.work_identity import virtual_pairs
from service.common.test_work_identity import edge
from service import structured_provider as s

class Stage2Tests(unittest.TestCase):
    def setUp(self):
        self.movie=edge(7,10,'original_story',101,'movie')
        self.book=edge(7,20,'represents_work',100,'book')
        self.conn=Mock()
    def test_exact_pairs_both_directions(self):
        self.conn.execute.return_value.fetchall.side_effect=[[self.movie,self.book],[self.book]]
        result=virtual_pairs(self.conn,s,[(10,20),(20,10),(10,21)])
        self.assertEqual(dict(result),{frozenset((10,20)):[(self.movie,[self.book])]})
    def test_empty_pairs(self):
        self.assertEqual(virtual_pairs(self.conn,s,[]),{})
        self.conn.execute.assert_not_called()
    def test_reverse_expandability(self):
        with patch.object(s,'rows',side_effect=[[self.book],[self.movie]]),patch.object(s,'resolve_work_books',return_value={7:[self.book]}):
            self.assertEqual(s.content_next_ids(self.conn,[20],[],[]),{20})
        with patch.object(s,'rows',side_effect=[[self.book],[]]),patch.object(s,'resolve_work_books',return_value={7:[self.book]}):
            self.assertEqual(s.content_next_ids(self.conn,[20],[],[10]),set())
    def test_forward_visited_book(self):
        with patch.object(s,'rows',return_value=[self.movie]),patch.object(s,'resolve_work_books',return_value={7:[self.book]}):
            self.assertEqual(s.content_next_ids(self.conn,[10],[],[20]),set())
            self.assertEqual(s.content_next_ids(self.conn,[10],[],[]),{10})
