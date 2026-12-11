import {eventId,logEvent,routeFields,type EvaluationContext} from '../utils/evaluationLog'
import SynapseLoading from './SynapseLoading'
import {useEffect,useRef,useState} from 'react'
import {explainPath} from '../api/explanation'
import {ApiError} from '../api/client'
import type {Route} from '../utils/graphSession'
import type {ExplainResponse} from '../types/explanation'
import './PathExplanation.css'

// Parent keys this component by the full selected route, including edge refs.
export default function PathExplanation({route,labels,evaluationContext}:{route:Route;labels:string[];evaluationContext?:EvaluationContext}){
 const [result,setResult]=useState<ExplainResponse|null>(null)
 const [busy,setBusy]=useState(false),[error,setError]=useState(''),[open,setOpen]=useState(false)
 const pending=useRef<AbortController|null>(null)
 const dialog=useRef<HTMLDialogElement>(null)
 useEffect(()=>()=>{pending.current?.abort();pending.current=null},[])
 useEffect(()=>{const el=dialog.current;if(open&&el&&!el.open)el.showModal();return ()=>{if(el?.open)el.close()}},[open])
 function close(){pending.current?.abort();pending.current=null;setBusy(false);setOpen(false)}
 async function generate(){
  const rootKey=route.nodes[0]
  if(!rootKey||pending.current||route.hops.length<2)return
  setOpen(true);setError('');if(result){logEvent('rag_view',{...evaluationContext,...routeFields(route)});return}
  const request_id=eventId(), started=performance.now(), fields={...evaluationContext,...routeFields(route)}
  logEvent('rag_request',{...fields,metadata:{request_id}})
  const controller=new AbortController();pending.current=controller;setBusy(true)
  try{
   const response=await explainPath({root_key:rootKey,paths:[{path_id:'selected-path',nodes:route.nodes,hops:route.hops}],personalize:true},controller.signal)
   if(pending.current!==controller||controller.signal.aborted)return
   if(response.path.path_id!=='selected-path'||!response.explanation?.text)throw new Error('Invalid response')
   setResult(response);logEvent('rag_success',{...fields,metadata:{request_id,latency_ms:Math.round(performance.now()-started)}});logEvent('rag_view',{...fields,metadata:{request_id}})
  }catch(e){logEvent('rag_failure',{...fields,metadata:{request_id,latency_ms:Math.round(performance.now()-started),aborted:controller.signal.aborted}});if(pending.current===controller&&!controller.signal.aborted){
   const code=e instanceof ApiError&&e.detail&&typeof e.detail==='object'&&'code' in e.detail?e.detail.code:null
   setError(code==='generation_disabled'||code==='generation_not_configured'?'설명 생성 기능이 설정되지 않았습니다.':code==='generation_timeout'||code==='generation_wait_timeout'?'응답 시간이 초과되었습니다. 다시 시도해 주세요.':e instanceof ApiError&&e.status===422?'현재 경로의 관계 근거를 확인할 수 없습니다. 다른 경로를 선택해 주세요.':'설명을 생성하지 못했습니다. 다시 시도해 주세요.')
  }}finally{if(pending.current===controller){pending.current=null;setBusy(false)}}
 }
 return <div className="path-explanation-action"><button type="button" className="path-explain-button" disabled={!route.nodes[0]||route.hops.length<2} title={route.hops.length<2?'연결을 두 번 이상 따라가면 설명을 볼 수 있어요.':undefined} onClick={()=>void generate()}><svg className="explain-sparkle" viewBox="0 0 24 24" width="22" height="22" fill="currentColor" aria-hidden="true"><path d="M12 1l2.8 8.2L23 12l-8.2 2.8L12 23l-2.8-8.2L1 12l8.2-2.8zM20 1l1 3 3 1-3 1-1 3-1-3-3-1 3-1z"/></svg>{result?'탐색 설명 보기':'탐색 설명 생성'}</button>{route.hops.length<2&&<small>연결을 두 번 이상 따라가면 설명을 볼 수 있어요.</small>}
 {open&&<dialog ref={dialog} className="path-explain-dialog" aria-labelledby="path-explain-title" onCancel={e=>{e.preventDefault();close()}} onClick={e=>{if(e.target===e.currentTarget)close()}}><header><h2 id="path-explain-title">탐색에서 발견한 의미</h2><button type="button" onClick={close} aria-label="설명 닫기">×</button></header><p className="path-explain-route">{labels.join(' → ')}</p><div aria-live="polite">{busy?<SynapseLoading message="탐색 경로의 연결을 분석하고 있어요" description="선택한 관계와 작품 정보를 바탕으로 설명을 생성하고 있습니다."/>:error?<div role="alert"><p>{error}</p><button onClick={()=>void generate()}>다시 시도</button></div>:result?<><p className="path-explain-text">{result.explanation.text}</p>{result.explanation.tags.length>0&&<div className="path-explain-tags">{result.explanation.tags.map(t=><span key={t}>{t}</span>)}</div>}<small className="path-explain-note">AI가 선택한 관계 근거를 바탕으로 생성한 해석입니다. {result.personalization_applied?'관심사 반영됨.':''}</small></>:null}</div></dialog>}</div>
}
