# Read-only HTTP checks of personalization strength on a running server.

import argparse
import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--user', default='personalization_test_01')
    parser.add_argument('--base-url', default='http://127.0.0.1:8000')
    args = parser.parse_args()
    with httpx.Client(timeout=60) as client:
        url = args.base_url.rstrip('/') + '/api/explore'
        for key in ('content:49640', 'entity:120'):
            baseline = None
            for level in range(4):
                r = client.post(url, json={'path':[key], 'external_user_key':args.user, 'personalization_level':level})
                assert r.status_code == 200, (r.status_code,r.text)
                data = r.json()
                keys = {c['node']['key'] for c in data['candidates']}
                assert data['effective_personalization_level'] == level
                assert len(keys) == data['candidate_count'] <= 3
                assert len(keys) <= data['pool_count'] <= 3+level
                if level == 0:
                    baseline = keys
                    assert not data['personalized']
                    assert all(c['score']['personalization']==0 for c in data['candidates'])
                m = data['selection_metrics']
                assert len(keys-baseline) == m['replacement_count'] <= level
                assert len(keys & baseline) == m['retained_count']
                if level == 0: floor = min(2,m['direction_count'])
                assert m['direction_count'] >= floor
                print('[PASS]',key,level, m)
        for level in (-1,4,True,1.5,'1'):
            r=client.post(url,json={'path':['content:49640'],'personalization_level':level})
            assert r.status_code==422,(level,r.status_code,r.text)
        print('[PASS] invalid levels (5/5)')

if __name__=='__main__': main()
