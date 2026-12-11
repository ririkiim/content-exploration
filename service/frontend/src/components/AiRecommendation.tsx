import { useEffect, useRef, useState } from 'react'
import { recommend, type Recommendation } from '../api/recommendation'
import { ApiError } from '../api/client'
import type { ExploreRequest } from '../types/exploration'
import { eventId, logEvent, routeFields, type EvaluationContext } from '../utils/evaluationLog'
import type { Route } from '../utils/graphSession'
import './AiRecommendation.css'
export default function AiRecommendation({body,route,context,onClose,onStart}:{body:ExploreRequest;route:Route;context:EvaluationContext;onClose:()=>void;onStart:(r:Recommendation)=>void}){
 const [result,setResult]=useState<Recommendation|null>(null)
 const [error,setError]=useState('')
 const [busy,setBusy]=useState(false)
 const pending=useRef<AbortController|null>(null)
 const dialog=useRef<HTMLDialogElement>(null)
 useEffect(()=>{const el=dialog.current;el?.showModal();return()=>{pending.current?.abort();if(el?.open)el.close()}},[])
 async function generate(){
  if(pending.current)return
  const controller=new AbortController();pending.current=controller;setBusy(true);setError('')
  const request_id=eventId(), started=performance.now()
  const fields={...context,...routeFields(route)}
  const metadata={feature:'ai_recommendation',request_id}
  logEvent('rag_request',{...fields,metadata})
  try{
   const response=await recommend(body,controller.signal)
   if(controller.signal.aborted)return
   if(response.status!=='ok'||!response.recommendation){setError(response.status==='not_offered'?'현재 경로에서는 AI 추천을 제공하지 않습니다.':'새로운 추천 작품을 찾지 못했습니다.');logEvent('rag_failure',{...fields,metadata:{...metadata,status:response.status}});return}
   setResult(response.recommendation)
   logEvent('rag_success',{...fields,metadata:{...metadata,cache_hit:response.cache_hit??false,latency_ms:Math.round(performance.now()-started),recommended_key:response.recommendation.content.content_key}})
   logEvent('rag_view',{...fields,metadata})
  }catch(e){
   logEvent('rag_failure',{...fields,metadata:{...metadata,aborted:controller.signal.aborted,status:e instanceof ApiError?e.status:null}})
   if(!controller.signal.aborted)setError(e instanceof ApiError&&e.detail==='generation_budget_exhausted'?'오늘 준비된 AI 이용 한도에 도달했습니다.':e instanceof ApiError&&e.status===429?'AI 요청이 많습니다. 잠시 후 다시 시도해 주세요.':'추천을 불러오지 못했습니다. 기존 탐색은 계속 이용할 수 있습니다.')
  }finally{if(pending.current===controller){pending.current=null;if(!controller.signal.aborted)setBusy(false)}}
 }
 // Start only after the virtual node was clicked. Timer avoids duplicate StrictMode effect calls.
 useEffect(()=>{const timer=window.setTimeout(()=>void generate(),0);return()=>window.clearTimeout(timer)},[]) // eslint-disable-line react-hooks/exhaustive-deps
 return <dialog ref={dialog} className="detail-modal ai-recommendation-dialog" onCancel={e=>{e.preventDefault();onClose()}} onClick={e=>{if(e.target===e.currentTarget)onClose()}} aria-label="AI 작품 추천"><section className="ai-recommendation-panel"><header><h2>✦ AI 작품 추천</h2><button onClick={onClose} aria-label="닫기">×</button></header><p>현재 탐색 경로와 관심사를 바탕으로 새로운 작품을 추천합니다.</p>{busy&&<p role="status">새로운 작품을 찾고 있어요…</p>}{error&&<p role="alert">{error}</p>}{result&&<><h3>{result.content.display_title||result.content.title}</h3><p>{result.content.content_type==='movie'?'영화':'드라마'} · {result.content.release_year??'연도 미상'}</p><h4>추천 이유</h4><p>{result.reason}</p><small>AI의 제안이며 기존 작품과의 검증된 직접 관계를 의미하지 않습니다.</small><button className="detail-explore" onClick={()=>onStart(result)}>이 작품에서 새롭게 탐색하기</button></>}</section></dialog>
}
