# Compute contextual relevance and overlap scores from concept and topic embeddings.

import argparse, json, hashlib
from collections import defaultdict
from pathlib import Path

import numpy as np
import psycopg
from service.personalization.db import database_url

p = argparse.ArgumentParser()
for name in ("concept", "topic", "policy", "output"):
    p.add_argument(name, type=Path)
a = p.parse_args()
policy = json.loads(a.policy.read_text())
assert policy["version"] == "contextual-ranking-v1"
assert not a.output.exists()

c = np.load(a.concept, allow_pickle=False)
t = np.load(a.topic, allow_pickle=False)
cv = {(str(i),str(l)):v for i,l,v in
      zip(c["concept_ids"],c["labels"],c["embeddings"])}
tv = {(int(i),int(o),str(l)):v for i,o,l,v in
      zip(t["topic_ids"],t["content_ids"],t["names"],t["name_embeddings"])}

vec, adj, tm, cm = {}, defaultdict(set), defaultdict(set), defaultdict(set)
with psycopg.connect(database_url(role="read")) as conn:
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    conn.execute("SET LOCAL jit=off")
    conn.execute("SET LOCAL statement_timeout='180s'")
    nodes = {k:(i,l) for k,i,l in conn.execute("""
        SELECT node_key,native_id,display_label FROM service_api_v1.node
        WHERE node_type IN ('CONCEPT','TOPIC')
    """)}
    for k,(i,l) in nodes.items():
        if k.startswith("concept:") and (str(i),l) in cv:
            vec[k] = cv[str(i),l]
    for x,y,g in conn.execute("""
        SELECT source_key,target_key,edge_group FROM service_api_v1.semantic_edge
    """):
        if g in ("CONTENT_CONCEPT","CONTENT_TOPIC"):
            adj[x].add(y)
            if g=="CONTENT_CONCEPT" and y in vec:
                cm[x].add(y)
            elif g=="CONTENT_TOPIC" and y in nodes:
                i,l = nodes[y]
                v = tv.get((int(i),int(x.split(":")[1]),l))
                if v is not None:
                    vec[y]=v
                    tm[x].add(y)
        elif x in nodes and y in nodes:
            adj[x].add(y)
            adj[y].add(x)
    for x,y in conn.execute("""
        SELECT source_key,target_key FROM service_api_v1.topic_candidate_edge
    """):
        adj[x].add(y)

rng=np.random.default_rng(42)
for k in sorted(tm):
    tm[k]=sorted(tm[k])
    rng.shuffle(tm[k])
bg=policy["background"]
assert all(k in tm for k in bg), "Background snapshot changed"

rel, dup = {}, {}
for n in sorted({len(tm[k]) for k in tm if cm.get(k)}):
    owners=[k for k in tm if len(tm[k])==n and cm.get(k)]
    refs=[k for k in bg if len(tm[k])>=n]
    minimum=policy["minimum_background"]
    if len(refs)<minimum:
        continue
    matrix=np.stack([vec[j] for k in refs for j in tm[k][:n]])
    concepts=sorted(set().union(*(cm[k] for k in owners)))
    means={}
    for i in range(0,len(concepts),256):
        ks=concepts[i:i+256]
        sim=np.stack([vec[k] for k in ks])@matrix.T
        means.update(zip(ks,sim.reshape(len(ks),len(refs),n).max(2).mean(1)))
    for k in owners:
        m=np.stack([vec[j] for j in tm[k]])
        for j in cm[k]:
            score=float((m@vec[j]).max())
            mean=float(means[j])
            if k in refs:
                if len(refs)<=minimum:
                    continue
                mean=(mean*len(refs)-score)/(len(refs)-1)
            rel[k,j]=score-mean

for root,neighbors in adj.items():
    ks=sorted((neighbors|{root}) & vec.keys())
    if len(ks)<2:
        continue
    m=np.stack([vec[k] for k in ks])
    for i in range(0,len(ks),256):
        sim=m[i:i+256]@m.T
        for r,j in zip(*np.where(sim>=policy["concept_topic"])):
            x=i+r
            if x>=j:
                continue
            types=sum(ks[z].startswith("topic:") for z in (x,j))
            limit=policy[["concept_concept","concept_topic","topic_topic"][types]]
            if sim[r,j]>=limit:
                dup[ks[x],ks[j]]=float(sim[r,j])

a.output.mkdir(parents=True)
for name,rows in [("relevance",rel),("duplicates",dup)]:
    f=a.output/(name+".tsv")
    with f.open("x") as out:
        for (x,y),v in sorted(rows.items()):
            out.write(f"{x}\t{y}\t{v}\n")
policy.update(relevance_count=len(rel),duplicate_pair_count=len(dup))

def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()

policy["input_sha256"]={
    "concept":sha(a.concept),
    "topic":sha(a.topic)
}
policy["artifact_sha256"]={
    n:sha(a.output/n) for n in ("relevance.tsv","duplicates.tsv")
}

(a.output/"policy.json").write_text(json.dumps(policy,ensure_ascii=False))
print("Vectors:",len(vec),"Relevance:",len(rel),"Overlap:",len(dup))
