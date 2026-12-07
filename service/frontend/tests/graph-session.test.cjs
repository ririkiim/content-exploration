const assert=require('node:assert/strict');const path=require('node:path');const g=require(path.join(process.argv[2],'utils','graphSession.js'));
const root={content_key:'content:1',content_id:1,content_type:'movie',display_title:'A',title:'A'};
const candidate=(from,key,id,depth=1)=>({from_key:from,node:{key,id,label:key,kind:'entity',entity_type:'PERSON'},provider:'structured',relations:[{role_label:'배우',edge_refs:[{table:'public.content_entity',id}]}],is_expandable:true,depth});
let s=g.createSession(root);assert.equal(s.edges.length,0);assert.deepEqual(s.visited,['content:1']);
s=g.mergeCandidates(s,s.active,[candidate('content:1','entity:2',2),candidate('content:1','entity:3',3)]);assert.equal(s.edges.length,2);assert.equal(s.visited.length,1);const pos=s.nodes['entity:2'];
s=g.selectNode(s,'entity:2');assert.deepEqual(s.active.nodes,['content:1','entity:2']);assert.equal(s.visited.length,2);
s=g.mergeCandidates(s,s.active,[candidate('entity:2','content:4',4,2)]);assert.equal(s.nodes['entity:2'],pos);assert.equal(s.edges.length,3);
s=g.selectNode(s,'content:4');assert.deepEqual(s.active.hops.map(h=>h.edge_refs[0].id),[2,4]);
s=g.selectNode(s,'entity:3');assert.deepEqual(s.active.nodes,['content:1','entity:3']);assert.equal(s.visited.length,4);assert.equal(s.edges.length,3);
s=g.mergeCandidates(s,s.active,[candidate('entity:3','content:4',5,2),candidate('entity:3','content:5',6,2)]);assert.equal(s.edges.length,4);assert.equal(Object.keys(s.nodes).length,5);
s=g.toggleBranch(s,'entity:3');assert.equal(g.visibleKeys(s).has('content:5'),false);assert.equal(s.edges.length,4);s=g.toggleBranch(s,'entity:3');assert.equal(g.visibleKeys(s).has('content:5'),true);
let d=g.createSession(root);d=g.mergeCandidates(d,d.active,[candidate('content:1','entity:2',2),candidate('content:1','entity:3',3)]);d=g.selectNode(d,'entity:2');d=g.mergeCandidates(d,d.active,[candidate('entity:2','content:4',4)]);d=g.selectNode(d,'entity:3');d=g.mergeCandidates(d,d.active,[candidate('entity:3','content:4',5)]);assert.equal(Object.keys(d.nodes).length,4);assert.equal(d.edges.length,4);d=g.selectNode(d,'content:4');assert.deepEqual(d.active.hops.map(h=>h.edge_refs[0].id),[3,5]);
let cap=g.createSession(root);cap=g.mergeCandidates(cap,cap.active,Array.from({length:160},(_,i)=>candidate('content:1',`entity:${i+2}`,i+2)));assert.equal(Object.keys(cap.nodes).length,150);assert.equal(cap.edges.length,149);assert.equal(new Set(Object.values(cap.nodes).map(n=>`${n.x},${n.y}`)).size,150);
assert.equal(d.routes.filter(r=>r.nodes.at(-1)==='content:4').length,2);
let deep=g.createSession(root);for(let i=1;i<=10;i++){const key=`entity:${i+1}`;deep=g.mergeCandidates(deep,deep.active,[candidate(deep.active.nodes.at(-1),key,i+1,i)]);deep=g.selectNode(deep,key)}assert.equal(deep.active.hops.length,10);assert.equal(g.mergeCandidates(deep,deep.active,[candidate('entity:11','entity:12',12)]),deep);
console.log('PASS: graph session scenarios (branching, visited, references, collapse, deduplication, limits)');
const all=Object.values(cap.nodes);for(let i=0;i<all.length;i++)for(let j=i+1;j<all.length;j++)assert.ok(Math.hypot(all[i].x-all[j].x,all[i].y-all[j].y)>=210);
assert.equal(s.nodes['entity:2'],pos);console.log('PASS: fixed positions and spacing');
const layout=require(path.join(process.argv[2],'utils','graphLayout.js'));
let overlap=g.createSession(root);
overlap=g.mergeCandidates(overlap,overlap.active,[candidate('content:1','entity:2',2),candidate('content:1','entity:3',3),candidate('content:1','entity:4',4)]);
overlap=g.selectNode(overlap,'entity:3');
const oldNodes={...overlap.nodes};
overlap=g.mergeCandidates(overlap,overlap.active,[candidate('entity:3','content:5',5),candidate('entity:3','content:6',6),candidate('entity:3','content:7',7)]);
for(const [key,n] of Object.entries(oldNodes))assert.equal(overlap.nodes[key],n);
for(const e of overlap.edges.filter(e=>e.source==='entity:3')){
 const a=overlap.nodes[e.source],b=overlap.nodes[e.target];
 const occupied=Object.entries(overlap.nodes).filter(([k])=>k!==e.target).map(([,n])=>n);
 const segments=overlap.edges.filter(other=>other!==e).map(other=>({a:overlap.nodes[other.source],b:overlap.nodes[other.target]}));
 assert.equal(layout.placementCost(a,b,occupied,segments),0);
}
console.log('PASS: three sibling edges avoid nodes and overlap; existing positions unchanged');

let mixed=g.createSession(root);mixed=g.mergeCandidates(mixed,mixed.active,[{...candidate('content:1','concept:x',1),provider:'contextual',node:{key:'concept:x',id:'x',kind:'concept',label:'개념'},relations:[{role_label:'개념',edge_refs:[{table:'graph_store_v1.edge',id:'edge:x'}]}]}]);mixed=g.selectNode(mixed,'concept:x');assert.equal(mixed.active.hops[0].edge_refs[0].id,'edge:x');console.log('PASS: contextual graph reference');
