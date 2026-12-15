# Tests for onboarding helpers.

import os
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from fastapi import HTTPException
from service.backend.onboarding import COOKIE, key_from, resolve_profile_key, require_json, Submission
from service.personalization.storage.user_preference import validate_preferences

class OnboardingTests(unittest.TestCase):
    def test_cookie_identity(self):
        key = 'anon_' + 'a'*43
        request = SimpleNamespace(cookies={COOKIE:key})
        self.assertEqual(key_from(request),key)
        self.assertEqual(resolve_profile_key(request,None),key)
        with self.assertRaises(HTTPException): resolve_profile_key(request,'test_user_01')
        with self.assertRaises(HTTPException): resolve_profile_key(SimpleNamespace(cookies={}),key)
    def test_public_mode(self):
        with patch.dict(os.environ, {'PROFILE_SECURE_COOKIE':'1'}):
            with self.assertRaises(HTTPException): resolve_profile_key(SimpleNamespace(cookies={}), 'test_user_01')
    def test_validation(self):
        p=Submission(preferences=[{'preference_type':'genre','preference_value':'드라마','target_content_type':'tv'}])
        self.assertEqual(validate_preferences([x.model_dump() for x in p.preferences])[0]['preference_weight'],1.0)
        self.assertEqual(validate_preferences([]),[])
        with self.assertRaises(ValueError): validate_preferences([{'preference_type':'genre','preference_value':'드라마'}])
    def test_json(self):
        require_json(SimpleNamespace(headers={'content-type':'application/json'}))
        with self.assertRaises(HTTPException): require_json(SimpleNamespace(headers={'content-type':'text/plain'}))
        with self.assertRaises(HTTPException): require_json(SimpleNamespace(headers={'content-type':'application/json','sec-fetch-site':'cross-site'}))
