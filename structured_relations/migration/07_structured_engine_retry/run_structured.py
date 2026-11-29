import argparse,json,os,time
from pathlib import Path
from structured_candidates import get_structured_candidates

def main():
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.conninfo import make_conninfo
    from dotenv import load_dotenv
    p=argparse.ArgumentParser(); p.add_argument('path',nargs='+'); p.add_argument('--limit',type=int,default=30); args=p.parse_args()
    root=Path(__file__).resolve().parents[2]; load_dotenv(root/'.env')
    db=os.environ['INTEGRATED_DATABASE_NAME']
    if db!='content_exploration_shared_20261128': raise RuntimeError('Unexpected database')
    start=time.perf_counter()
    with psycopg.connect(make_conninfo(os.environ['DATABASE_URL'],dbname=db),row_factory=dict_row,connect_timeout=8) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        conn.execute("SET LOCAL statement_timeout='30s'")
        state=conn.execute("SELECT current_database() db,current_setting('transaction_read_only') ro").fetchone()
        if state!={'db':db,'ro':'on'}: raise RuntimeError('Unsafe connection')
        candidates=get_structured_candidates(conn,args.path,args.limit)
    print(json.dumps({'elapsed_seconds':round(time.perf_counter()-start,3),'count':len(candidates),'candidates':candidates},ensure_ascii=False,indent=2))
if __name__=='__main__': main()
