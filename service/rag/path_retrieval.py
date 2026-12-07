"""RAG 07-1/2: selected paths, exact physical edge references, read only.
Caller supplies a dict-row connection in a repeatable-read read-only transaction.
No generation, writes, or external requests. Context providers are not yet supported.
"""
from time import perf_counter
from service.common.exploration_policy import MAX_PATH_NODES, MAX_EXPLANATION_PATHS, MAX_NODE_KEY_LENGTH
from service.rag import retrieval as legacy
from service.common.work_identity import normalize_work_keys, virtual_pairs

MAX_EDGE_REFS_PER_HOP = 64
MAX_BIGINT = 2**63 - 1


def validate_edge_ref(ref):
    if not isinstance(ref, dict) or set(ref) != {"table", "id"}:
        raise ValueError("Invalid edge reference")

    table, ident = ref["table"], ref["id"]

    if table == "public.content_entity":
        valid = type(ident) is int and 1 <= ident <= MAX_BIGINT
    elif table == "graph_store_v1.edge":
        valid = type(ident) is str and bool(ident.strip()) and len(ident) <= 4096
    else:
        valid = False

    if not valid:
        raise ValueError("Unsupported or invalid edge reference")

    return table, ident


def validate_request(request):
    if not isinstance(request, dict) or set(request) != {'root_key', 'paths'}:
        raise ValueError('Expected root_key and paths')
    def key(value):
        if not isinstance(value, str) or len(value) > MAX_NODE_KEY_LENGTH:
            raise ValueError('Invalid node key')

        kind, _, ident = value.partition(":")
        if kind in ("content", "entity"):
            legacy.structured.parse(value)
        elif kind not in ("concept", "topic", "era") or not ident or any(c.isspace() for c in ident):
            raise ValueError("Invalid contextual node key")
    key(request['root_key'])
    paths = request['paths']
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_EXPLANATION_PATHS:
        raise ValueError('Invalid path count')
    ids = set()
    for path in paths:
        if not isinstance(path, dict) or set(path) != {'path_id', 'nodes', 'hops'}:
            raise ValueError('Invalid path fields')
        pid = path['path_id']
        if not isinstance(pid, str) or not pid.strip() or len(pid) > 128 or pid in ids:
            raise ValueError('Invalid or duplicate path_id')
        ids.add(pid)
        nodes, hops = path['nodes'], path['hops']
        if not isinstance(nodes, list) or not 2 <= len(nodes) <= MAX_PATH_NODES:
            raise ValueError('Invalid path length')
        for node in nodes:
            key(node)
        if not isinstance(hops, list) or len(hops) != len(nodes)-1:
            raise ValueError('Hop count mismatch')
        for a, b, hop in zip(nodes, nodes[1:], hops):
            structured_pair = all(
                k.startswith(("content:", "entity:"))
                for k in (a, b)
            )
            expected_table = (
                "public.content_entity" if structured_pair
                else "graph_store_v1.edge"
            )
            if not isinstance(hop, dict) or set(hop) != {'edge_refs'}:
                raise ValueError('Invalid hop fields')
            refs = hop['edge_refs']
            if not isinstance(refs, list) or not 1 <= len(refs) <= MAX_EDGE_REFS_PER_HOP:
                raise ValueError('Invalid edge reference count')
            seen = set()
            for ref in refs:
                identity = validate_edge_ref(ref)
                if identity[0] != expected_table:
                    raise ValueError("Reference type does not match hop endpoints")
                if identity in seen:
                    raise ValueError("Duplicate edge reference")
                seen.add(identity)


def retrieve_structured_paths(conn, request):
    started = perf_counter()
    validate_request(request)
    raw_keys = list(dict.fromkeys([request['root_key']] + [k for p in request['paths'] for k in p['nodes']]))
    mapping = dict(zip(raw_keys, normalize_work_keys(conn, legacy.structured, raw_keys)))
    root = mapping[request['root_key']]
    paths = []
    pairs = set()
    signatures = set()
    for p in request['paths']:
        nodes = [mapping[k] for k in p['nodes']]
        if nodes[0] != root or len(set(nodes)) != len(nodes):
            raise ValueError('Root mismatch or repeated canonical node')
        signature = (tuple(nodes), tuple(tuple(sorted(r['id'] for r in h['edge_refs'])) for h in p['hops']))
        if signature in signatures:
            raise ValueError('Duplicate selected path')
        signatures.add(signature)
        for a,b in zip(nodes,nodes[1:]):
            pairs.add((a,b))
        paths.append({'path_id':p['path_id'], 'nodes':nodes, 'hops':p['hops']})
    nodes = legacy.load_nodes(conn, list(set(mapping.values())))
    for p in paths:
        if any(nodes[k].get('entity_type') == 'WORK' for k in p['nodes'][:-1]):
            raise ValueError('WORK is terminal')
    direct = sorted((a,b) for a,b in pairs if a.split(':')[0] != b.split(':')[0])
    virtual = sorted((a,b) for a,b in pairs if a.startswith('content:') and b.startswith('content:'))
    if len(direct)+len(virtual)!=len(pairs):
        raise ValueError('Unsupported relation')
    bridges = virtual_pairs(conn, legacy.structured, [tuple(legacy.structured.parse(k)[1] for k in pair) for pair in virtual])
    bridge_pairs = set()
    for items in bridges.values():
        for original, books in items:
            for row in [original]+books:
                bridge_pairs.add((f"content:{row['content_id']}", f"entity:{row['root_id']}"))
    available = legacy.load_edges(conn, sorted(set(direct)|bridge_pairs))
    selected = {}
    for p in paths:
        for a,b,hop in zip(p['nodes'],p['nodes'][1:],p['hops']):
            is_virtual = (a,b) in virtual
            if is_virtual:
                key = frozenset(legacy.structured.parse(k)[1] for k in (a,b))
                items = bridges.get(key, [])
                physical = {row['content_entity_id']:row for original, books in items for row in [original]+books}
                by_id = {e['content_entity_id']:e for row in physical.values() for e in available[(row['content_id'],row['root_id'])] if e['content_entity_id'] in physical}
            else:
                by_id = {e['content_entity_id']:e for e in available[legacy.pair_identity(a,b)] if e['role']!='represents_work'}
            ids = tuple(sorted(r['id'] for r in hop['edge_refs']))
            if not set(ids).issubset(by_id):
                raise ValueError('Edge does not match endpoints or is no longer eligible')
            if is_virtual:
                # Every selected physical edge must participate in a complete bridge.
                complete = set()
                for original, books in items:
                    oid = original['content_entity_id']
                    bids = {r['content_entity_id'] for r in books} & set(ids)
                    if oid in ids and bids:
                        complete.update({oid}|bids)
                if complete != set(ids):
                    raise ValueError('Incomplete original-work bridge')
            selected[(a,b,ids)] = [by_id[i] for i in ids]
    edge_ids = {i for _,_,ids in selected for i in ids}
    evidence = legacy.load_evidence(conn, edge_ids)
    relations = {}
    relation_keys = {}
    for index, ((a,b,ids),edges) in enumerate(sorted(selected.items()),1):
        ref = f'R{index}'  # local output reference, never a persistent edge identifier
        relation_keys[(a,b,ids)] = ref
        if (a,b) in virtual:
            relations[ref] = {'from_key':a,'to_key':b,'direction':'movie_to_book' if nodes[a]['content_type']=='movie' else 'book_to_movie','relations':[{'role':'original_work','work_ids':sorted({e['canonical_entity_id'] for e in edges}),'edges':[{**e,'evidence':evidence.get(e['content_entity_id'],[])} for e in edges]}]}
        else:
            relations[ref] = legacy.build_relation(a,b,{legacy.pair_identity(a,b):edges},evidence)
    output_paths = []
    for p in paths:
        refs = [relation_keys[(a,b,tuple(sorted(r['id'] for r in h['edge_refs'])))] for a,b,h in zip(p['nodes'],p['nodes'][1:],p['hops'])]
        output_paths.append({'path_id':p['path_id'],'nodes':p['nodes'],'relation_refs':refs})
    return {'retrieval_version':'selected-path-v2','provider_scope':'structured_only','root_key':root,'paths':output_paths,'nodes':nodes,'relations':relations,'metrics':{'node_count':len(nodes),'physical_edge_count':len(edge_ids),'evidence_count':sum(map(len,evidence.values())),'relation_count':len(relations),'elapsed_seconds':round(perf_counter()-started,6)}}


def retrieve_selected_paths(conn, request):
    from service.rag.contextual_retrieval import load_selected_contextual_edges

    validate_request(request)
    structured = lambda k: k.startswith(("content:", "entity:"))
    raw = list(dict.fromkeys([request["root_key"]] +
        [k for p in request["paths"] for k in p["nodes"]]))

    if all(map(structured, raw)):
        if any(r["table"] != "public.content_entity"
               for p in request["paths"] for h in p["hops"] for r in h["edge_refs"]):
            raise ValueError("Invalid structured reference")
        return retrieve_structured_paths(conn, request)

    started = perf_counter()
    keys = [k for k in raw if structured(k)]
    mapping = dict(zip(keys, normalize_work_keys(conn, legacy.structured, keys)))
    mapping.update({k:k for k in raw if not structured(k)})
    nodes = legacy.load_nodes(conn, list(set(mapping[k] for k in keys)))
    for row in conn.execute("""
        SELECT * FROM service_api_v1.node
        WHERE node_key COLLATE "C" = ANY(%s::text[])
    """, ([k for k in raw if not structured(k)],)):
        k = row["node_key"]
        nodes[k] = {"key":k, "kind":k.split(":")[0],
                    "label":row["display_label"], "id":row["native_id"]}

    if set(nodes) != set(mapping.values()):
        raise ValueError("Unknown or inactive node")

    root = mapping[request["root_key"]]
    relations, paths, physical, evidence = {}, [], set(), set()

    for path in request["paths"]:
        ks = [mapping[k] for k in path["nodes"]]
        if ks[0] != root or len(set(ks)) != len(ks):
            raise ValueError("Root mismatch or repeated canonical node")
        if any(nodes[k].get("entity_type")=="WORK" for k in ks[:-1]):
            raise ValueError("WORK is terminal")

        refs = []
        for a,b,hop in zip(ks,ks[1:],path["hops"]):
            ids = [validate_edge_ref(r) for r in hop["edge_refs"]]
            if structured(a) and structured(b):
                if any(t!="public.content_entity" for t,i in ids):
                    raise ValueError("Invalid structured reference")
                part = retrieve_structured_paths(conn, {"root_key":a,
                    "paths":[{"path_id":"hop","nodes":[a,b],"hops":[hop]}]})
                rel = next(iter(part["relations"].values()))
                evidence.update(ev["evidence_id"] for g in rel["relations"]
                                for e in g["edges"] for ev in e.get("evidence",[]))
            else:
                if any(t!="graph_store_v1.edge" for t,i in ids):
                    raise ValueError("Invalid contextual reference")
                groups = {}
                for e in load_selected_contextual_edges(conn,a,b,[i for t,i in ids]):
                    groups.setdefault(e["relation_basis"],[]).append(e)
                rel = {"from_key":a,"to_key":b,"direction":"contextual",
                       "relations":[{"role":r,"edges":es} for r,es in sorted(groups.items())]}
            ref = f"R{len(relations)+1}"
            relations[ref] = rel
            refs.append(ref)
            physical.update(ids)
        paths.append({"path_id":path["path_id"],"nodes":ks,"relation_refs":refs})

    return {"retrieval_version":"selected-path-v2","provider_scope":"integrated",
            "root_key":root,"nodes":nodes,"relations":relations,"paths":paths,
            "metrics":{"node_count":len(nodes),"physical_edge_count":len(physical),
                       "evidence_count":len(evidence),"relation_count":len(relations),
                       "elapsed_seconds":round(perf_counter()-started,6)}}
