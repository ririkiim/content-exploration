import type { Candidate, GraphNode } from '../types/exploration'
import type { ContentSummary } from '../types/content'
import { requestRefs, type EdgeRef } from '../types/relation'
import { initialPositions, relationLabel, radialPosition } from './graphLayout'
export const MAX_HOPS=10, MAX_NODES=150, MAX_EDGES=300
export type Route={nodes:string[];hops:{edge_refs:EdgeRef[]}[]}
export type SessionNode={node:GraphNode;x:number;y:number;subtitle:string;terminal:boolean;route:Route}
export type SessionEdge={id:string;source:string;target:string;label:string;refs:EdgeRef[]}
export type Session={root:string;nodes:Record<string,SessionNode>;edges:SessionEdge[];active:Route;visited:string[];expanded:string[];collapsed:string[];routes:Route[]}
export function createSession(root:ContentSummary):Session {
 const key=root.content_key, route={nodes:[key],hops:[]}
 return {root:key,nodes:{[key]:{node:{...root,key,id:root.content_id,kind:'content',label:root.display_title},x:0,y:0,subtitle:'',terminal:false,route}},edges:[],active:route,visited:[key],expanded:[],collapsed:[],routes:[route]}
}
export function selectRoute(s:Session,route:Route):Session {
 return {...s,active:route,routes:s.routes.some(r=>expansionKey(r)===expansionKey(route))?s.routes:[...s.routes,route],visited:[...new Set([...s.visited,...route.nodes])],collapsed:s.collapsed.filter(k=>!route.nodes.slice(0,-1).includes(k))}
}
export function selectNode(s:Session,key:string):Session {
 const n=s.nodes[key]; if(!n)return s
 const i=s.active.nodes.indexOf(key)
 if(i>=0)return selectRoute(s,{nodes:s.active.nodes.slice(0,i+1),hops:s.active.hops.slice(0,i)})
 const from=s.active.nodes.at(-1), edge=s.edges.find(e=>e.source===from&&e.target===key)
 return selectRoute(s,edge&&s.active.hops.length<MAX_HOPS?{nodes:[...s.active.nodes,key],hops:[...s.active.hops,{edge_refs:edge.refs}]}:n.route)
}
export function expansionKey(route:Route){return JSON.stringify(route.nodes)}
export function mergeCandidates(s:Session,route:Route,candidates:Candidate[]):Session {
 const from=route.nodes.at(-1); if(!from||!s.nodes[from]||route.hops.length>=MAX_HOPS)return s
 const parent=s.nodes[from], nodes={...s.nodes}, edges=[...s.edges], routes=[...s.routes]
 const fresh=[...new Map(candidates.filter(c=>c.from_key===from&&!nodes[c.node.key]&&!s.visited.includes(c.node.key)).map(c=>[c.node.key,c])).values()]
 const positions=initialPositions(fresh.map(c=>({key:c.node.key,provider:c.provider})))
 const combined=new Map<string,Candidate>()
 for(const c of candidates){
  if(c.from_key!==from)continue
  const old=combined.get(c.node.key)
  combined.set(c.node.key,old?{...old,relations:[...old.relations,...c.relations],is_expandable:old.is_expandable||c.is_expandable,terminal_reason:old.is_expandable||c.is_expandable?null:old.terminal_reason}:c)
 }
 for(const c of combined.values()){
  const key=c.node.key
  if(c.from_key!==from||s.visited.includes(key)||route.nodes.includes(key)||edges.some(e=>e.source===from&&e.target===key)||edges.length>=MAX_EDGES)continue
  const refs=requestRefs(c.relations.flatMap(r=>r.edge_refs)), label=relationLabel(c.relations)
  if(!nodes[key]){
   if(Object.keys(nodes).length>=MAX_NODES)continue
   const p=positions.find(p=>p.key===key);if(!p)continue
   const occupied=Object.values(nodes)
   const segments=edges.flatMap(e=>{
    const a=nodes[e.source],b=nodes[e.target]
    return a&&b?[{a,b}]:[]
   })
   const previous=nodes[route.nodes.at(-2)??'']
   const angle=from===s.root?Math.atan2(p.y,p.x):(previous?Math.atan2(parent.y-previous.y,parent.x-previous.x):0)+Math.atan2(p.y,Math.abs(p.x))+(p.side==='right'?Math.PI:0)
   const preferred=from===s.root?{x:parent.x+p.x,y:parent.y+p.y}:undefined
   const {x,y}=radialPosition(parent,occupied,angle,segments,preferred)
   nodes[key]={node:c.node,x,y,subtitle:label,terminal:!c.is_expandable&&c.terminal_reason!=='hop_limit',route:{nodes:[...route.nodes,key],hops:[...route.hops,{edge_refs:refs}]}}
  }
  const candidateRoute={nodes:[...route.nodes,key],hops:[...route.hops,{edge_refs:refs}]}
  if(!routes.some(r=>expansionKey(r)===expansionKey(candidateRoute)))routes.push(candidateRoute)
  edges.push({id:JSON.stringify([from,key]),source:from,target:key,label,refs})
 }
 return {...s,nodes,edges,routes,expanded:[...new Set([...s.expanded,expansionKey(route)])]}
}
export function visibleKeys(s:Session):Set<string>{
 const visible=new Set([s.root]);let changed=true
 while(changed){changed=false;for(const e of s.edges){if(visible.has(e.source)&&!s.collapsed.includes(e.source)&&!visible.has(e.target)){visible.add(e.target);changed=true}}}
 return visible
}
export function toggleBranch(s:Session,key:string):Session {
 const collapsed=s.collapsed.includes(key)?s.collapsed.filter(k=>k!==key):[...s.collapsed,key]
 const next={...s,collapsed};const visible=visibleKeys(next)
 const i=s.active.nodes.findIndex(k=>!visible.has(k));return i<0?next:selectRoute(next,{nodes:s.active.nodes.slice(0,i),hops:s.active.hops.slice(0,i-1)})
}
