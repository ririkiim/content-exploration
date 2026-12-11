import { evaluationSessionId } from './evaluationSession'
import type { Route } from './graphSession'
type EventType = 'session_start'|'search'|'search_select'|'exploration_start'|'node_select'|'node_expand'|'path_change'|'detail_view'|'rag_request'|'rag_success'|'rag_failure'|'rag_view'|'exploration_end'|'expansion_feedback'
export type EvaluationContext = { exploration_id?: string; root_key?: string }
type Fields = EvaluationContext & { target_key?: string; hop_depth?: number; path?: Route; metadata?: Record<string,unknown> }
export function eventId(): string {
 const b=crypto.getRandomValues(new Uint8Array(16)); b[6]=(b[6]!&15)|64; b[8]=(b[8]!&63)|128
 const h=Array.from(b,v=>v.toString(16).padStart(2,'0')).join('')
 return `${h.slice(0,8)}-${h.slice(8,12)}-${h.slice(12,16)}-${h.slice(16,20)}-${h.slice(20)}`
}
let started=false
export function logEvent(event_type:EventType, fields:Fields={}):void {
 try {
  const session_id=evaluationSessionId()
  const send=(type:EventType, data:Fields)=>{
   const body=JSON.stringify({...data,event_type:type,event_uuid:eventId(),session_id,client_created_at:new Date().toISOString()})
   const post=()=>fetch('/api/evaluation',{method:'POST',headers:{'Content-Type':'application/json'},body,keepalive: new TextEncoder().encode(body).length<60000})
   void post().then(r=>{if(r.status>=500)return post()}).catch(()=>post()).catch(()=>undefined)
  }
  if(!started){started=true;let seen=false;try{seen=sessionStorage.getItem('synapse-evaluation-started')===session_id;sessionStorage.setItem('synapse-evaluation-started',session_id)}catch{/* storage unavailable */}if(!seen)send('session_start',{})}
  if(event_type!=='session_start')send(event_type,fields)
 } catch { /* Evaluation must never interrupt exploration. */ }
}
export function routeFields(route:Route):Fields {return {root_key:route.nodes[0],target_key:route.nodes.at(-1),hop_depth:route.hops.length,path:route}}

export async function saveExpansionFeedback(fields:Fields, uuid:string):Promise<void>{
 const body=JSON.stringify({...fields,event_type:'expansion_feedback',event_uuid:uuid,session_id:evaluationSessionId(),client_created_at:new Date().toISOString()})
 const response=await fetch('/api/evaluation',{method:'POST',headers:{'Content-Type':'application/json'},body})
 if(!response.ok)throw new Error('Feedback save failed')
}
