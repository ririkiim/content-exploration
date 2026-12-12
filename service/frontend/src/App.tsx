import AiRecommendation from './components/AiRecommendation'
import { recommendationStatus } from './api/recommendation'
import { eventId, logEvent, routeFields, saveExpansionFeedback } from './utils/evaluationLog'
import SynapseLoading, { SynapseMark } from './components/SynapseLoading'
import FeedbackButtons from './components/detail/FeedbackButtons'
import PathExplanation from './components/PathExplanation'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import type { ContentSummary } from './types/content'
import type { PersonalizationLevel } from './types/exploration'
import { explore } from './api/exploration'
import SearchPanel from './components/search/SearchPanel'
import ContentDetailPanel from './components/detail/ContentDetailPanel'
import InitialGraph from './components/graph/InitialGraph'
import { createSession, selectNode, selectRoute, mergeCandidates, expansionKey, toggleBranch, MAX_HOPS, MAX_NODES, MAX_EDGES, type Session, type Route } from './utils/graphSession'
import './App.css'
import Onboarding from './components/profile/Onboarding'
import {bootstrapProfile, type Profile} from './api/profile'

function DetailModal({children,onClose}:{children:ReactNode;onClose:()=>void}) {
 const dialog=useRef<HTMLDialogElement>(null)
 useEffect(()=>{const el=dialog.current;if(el&&!el.open)el.showModal();return ()=>{if(el?.open)el.close()}},[])
 return <dialog ref={dialog} className="detail-modal" aria-label="상세 정보" onCancel={event=>{event.preventDefault();onClose()}} onClick={event=>{if(event.target===event.currentTarget)onClose()}}>{children}</dialog>
}

function Exploration({root,onStart,onReset,level}:{root:ContentSummary;level:PersonalizationLevel;onStart:(content:ContentSummary)=>void;onReset:()=>void}) {
 const [session,setSession]=useState(()=>createSession(root))
 const [explorationId]=useState(eventId)
 const context={exploration_id:explorationId,root_key:root.content_key}
 const current=useRef(session), pending=useRef<AbortController|null>(null)
 const [focusRequest,setFocusRequest]=useState({key:root.content_key,serial:0})
 function focus(key:string){setFocusRequest(p=>({key,serial:p.serial+1}))}
 const [aiEnabled,setAiEnabled]=useState(false)
 const [aiOffers,setAiOffers]=useState<Record<string,{visited:string[];count:number}>>({})
 const [aiOpen,setAiOpen]=useState(false)
 useEffect(()=>{const c=new AbortController();recommendationStatus(c.signal).then(r=>{if(!c.signal.aborted)setAiEnabled(r.enabled)}).catch(()=>{});return()=>c.abort()},[])
 const [selected,setSelected]=useState<string|null>(null)
 const [showLabels,setShowLabels]=useState(true)
 const selectedNode=selected?session.nodes[selected]?.node:undefined
 const selectedContent:ContentSummary|null=selectedNode?.kind==='content'?{content_id:selectedNode.id,content_key:selectedNode.key,content_type:selectedNode.content_type,title:selectedNode.title,display_title:selectedNode.display_title,original_title:null,release_year:selectedNode.release_year,image_url:selectedNode.image_url,image_source:selectedNode.image_source,has_image:selectedNode.has_image}:null
 const [status,setStatus]=useState('노드를 클릭해 상세 정보를 확인하고 탐색 버튼으로 확장하세요.')
 const [failed,setFailed]=useState(false)
 const [loading,setLoading]=useState(false)
 const [result,setResult]=useState<{id:string;route:Route;label:string;rating?:'useful'|'not_useful'}|null>(null)
 const [dismissed,setDismissed]=useState<string|null>(null)
 const [saving,setSaving]=useState(false), [ratingError,setRatingError]=useState('')
 const pathScroll=useRef<HTMLDivElement>(null)
 const routeKey=expansionKey(session.active)
 useEffect(()=>{const el=pathScroll.current;if(el)el.scrollLeft=el.scrollWidth},[routeKey])
 async function rate(rating:'useful'|'not_useful'){
  if(!result||saving||result.rating===rating)return
  setSaving(true);setRatingError('')
  try{await saveExpansionFeedback({...context,...routeFields(result.route),metadata:{expansion_id:result.id,rating}},eventId());setResult(old=>old?.id===result.id?{...old,rating}:old)}catch{setRatingError(result.id)}finally{setSaving(false)}
 }
 useEffect(()=>()=>pending.current?.abort(),[])
 useEffect(()=>{const timer=window.setTimeout(()=>logEvent('exploration_start',{exploration_id:explorationId,...routeFields(createSession(root).active)}),0);return ()=>window.clearTimeout(timer)},[explorationId,root])
 function endExploration(){logEvent('exploration_end',{...context,...routeFields(current.current.active)})}
 function update(next:Session){current.current=next;setSession(next)}
 function cancel(){setAiOpen(false);pending.current?.abort();pending.current=null;setLoading(false);setFailed(false)}
 async function expand(next:Session){
  const key=next.active.nodes.at(-1)!, n=next.nodes[key]
  if(!n)return
  if(next.active.hops.length>=MAX_HOPS ){setStatus('더 이상 확장할 수 없습니다.');return}
  if(next.expanded.includes(expansionKey(next.active))){setStatus('기존 탐색 결과를 유지합니다.');return}
  if(Object.keys(next.nodes).length>=MAX_NODES||next.edges.length>=MAX_EDGES){setStatus('세션 그래프 제한에 도달했습니다.');return}
  const controller=new AbortController();pending.current=controller;setLoading(true);setStatus('관계 불러오는 중…')
  try{
   const response=await explore({path:next.active.nodes,visited_node_keys:next.visited,personalization_level:level},controller.signal)
   if(controller.signal.aborted||pending.current!==controller)return
   if(JSON.stringify(response.path)!==JSON.stringify(next.active.nodes))throw new Error('Path mismatch')
   const merged=mergeCandidates(current.current,next.active,response.candidates);update(merged)
   setAiOffers(old=>({...old,[expansionKey(next.active)]:{visited:[...next.visited],count:response.eligible_candidate_count}}))
   const added=merged.edges.slice(next.edges.length);
   const expansion_id=eventId();
   if(added.length){setResult({id:expansion_id,route:next.active,label:n.node.label});setDismissed(null);setRatingError('')}
   logEvent('node_expand',{...context,...routeFields(next.active),metadata:{expansion_id,candidate_count:response.candidates.length,added_edges:added.length}})
   for(const edge of added)logEvent('node_expand',{...context,...routeFields(next.active),metadata:{expansion_id,record_kind:'displayed_edge',target_key:edge.target,relation_label:edge.label,edge_refs:edge.refs}})
   setStatus(merged.edges.length===next.edges.length?'표시할 새로운 관계 후보가 없습니다.':'노드를 선택해 탐색을 이어가세요.')
  }catch{if(!controller.signal.aborted&&pending.current===controller){setFailed(true);setStatus('관계 조회 실패')}}
  finally{if(pending.current===controller){pending.current=null;setLoading(false)}}
 }
 function expandSelected(){
  setSelected(null);focus(current.current.active.nodes.at(-1)!);void expand(current.current)
 }
 function selectGraph(key:string){
  if(pending.current&&current.current.active.nodes.at(-1)===key)return
  cancel();const next=selectNode(current.current,key);update(next);setSelected(key);logEvent('node_select',{...context,...routeFields(next.active)});logEvent('detail_view',{...context,...routeFields(next.active),target_key:key})
  setStatus('상세 정보를 확인한 뒤 탐색 버튼을 누르세요.')
 }
 function showInfo(key:string){
  if(current.current.active.nodes.at(-1)===key){setSelected(key);logEvent('detail_view',{...context,...routeFields(current.current.active)})}
 }
 const offer=aiOffers[routeKey]
 const showAi=aiEnabled&&!loading&&!!offer&&offer.count<6&&session.active.hops.length<MAX_HOPS&&!session.collapsed.includes(session.active.nodes.at(-1)!)
 const activeKey=session.active.nodes.at(-1)!, routeOptions=session.routes.filter(r=>r.nodes.at(-1)===activeKey), hasChildren=session.edges.some(e=>e.source===activeKey)
 return <>{aiOpen&&showAi&&<AiRecommendation key={routeKey} body={{path:session.active.nodes,visited_node_keys:session.visited,personalization_level:level}} route={session.active} context={context} onClose={()=>setAiOpen(false)} onStart={r=>{logEvent('exploration_end',{...context,...routeFields(current.current.active),metadata:{source:'ai_recommendation',recommended_key:r.content.content_key}});onStart(r.content)}}/>}<div className="explore-toolbar"><SearchPanel evaluationContext={context} compact selectedKey={activeKey} onSelect={content=>{if(content.content_key!==root.content_key&&window.confirm('현재 탐색을 종료하고 새 작품에서 시작할까요?')){endExploration();onStart(content)}}}/><button onClick={()=>{endExploration();onReset()}}>새로운 탐색</button></div><div className="path-bar"><div className="path-bar-heading"><span>현재 탐색 경로</span></div>{routeOptions.length>1&&<label>연결 경로 선택 <select value={expansionKey(session.active)} onChange={event=>{const route=routeOptions.find(r=>expansionKey(r)===event.target.value);if(route){cancel();const next=selectRoute(current.current,route);update(next);logEvent('path_change',{...context,...routeFields(next.active),metadata:{source:'route_selector'}});focus(next.active.nodes.at(-1)!);setSelected(next.active.nodes.at(-1)??null)}}}>{routeOptions.map(r=><option key={expansionKey(r)} value={expansionKey(r)}>{r.nodes.map(k=>session.nodes[k]?.node.label).join(' → ')}</option>)}</select></label>}<div className="path-scroll" ref={pathScroll}>{session.active.nodes.map((key,i)=><span key={key}>{i>0?' → ':''}<button aria-current={key===activeKey?'step':undefined} onClick={()=>{cancel();const s=current.current;const next=selectRoute(s,{nodes:s.active.nodes.slice(0,i+1),hops:s.active.hops.slice(0,i)});update(next);logEvent('path_change',{...context,...routeFields(next.active),metadata:{source:'breadcrumb'}});focus(key);setSelected(null);setStatus('이전 탐색 경로로 이동했습니다.')}}>{session.nodes[key]?.node.label}</button></span>)}<span aria-hidden="true"> → </span><PathExplanation evaluationContext={context} key={JSON.stringify(session.active)} route={session.active} labels={session.active.nodes.map(k=>session.nodes[k]?.node.label??k)}/></div></div><div className="workspace-body"><section className="graph-panel" aria-label="관계 탐색"><div className="graph-heading"><h2>관계 탐색</h2><label><input type="checkbox" checked={showLabels} onChange={e=>setShowLabels(e.target.checked)}/> 관계 이름 표시</label></div><div className="graph-controls"><div className="graph-status" aria-live="polite">{status} {failed&&<button onClick={()=>{setFailed(false);void expand(current.current)}}>다시 시도</button>} {hasChildren&&<button disabled={loading} onClick={()=>{update(toggleBranch(current.current,activeKey));setSelected(null)}}>{session.collapsed.includes(activeKey)?'가지 펼치기':'가지 접기'}</button>}</div><div className="expansion-rating-slot">{result&&dismissed!==result.id&&<aside className="expansion-rating" aria-label="탐색 결과 평가"><div className="rating-copy"><strong>이번 탐색 결과가 유용했나요?</strong><span title={result.label}>{result.label} · 새롭게 발견한 연결</span>{ratingError===result.id&&<small role="alert">저장 실패. 다시 시도해 주세요.</small>}</div><div className="rating-actions">{(['useful','not_useful'] as const).map(r=><button key={r} type="button" aria-pressed={result.rating===r} disabled={saving||result.rating===r} onClick={()=>void rate(r)}><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" style={r==='not_useful'?{transform:'rotate(180deg)'}:undefined}><path d="M7 10v10H3V10zM7 10l5-7c2 0 3 2 2 5l-1 2h6a2 2 0 0 1 2 2l-2 6a3 3 0 0 1-3 2H7"/></svg>{r==='useful'?'유용해요':'아쉬워요'}</button>)}</div><button className="rating-close" type="button" aria-label="이번 평가 닫기" onClick={()=>setDismissed(result.id)}>×</button></aside>}{(!result||dismissed===result.id)&&<div className="rating-placeholder">새로운 연결을 발견하면 탐색 결과를 평가할 수 있어요.</div>}</div></div><div className="graph-stage"><InitialGraph showAi={showAi} onAi={()=>{setSelected(null);setAiOpen(true)}} showLabels={showLabels} focusRequest={focusRequest} session={session} onSelect={selectGraph} onInfo={showInfo} onPaneClick={()=>setSelected(null)}/>{loading&&<div className="graph-loading"><SynapseLoading message="새로운 연결을 찾고 있어요" description="관련 콘텐츠를 탐색하고 있습니다." compact/></div>}</div></section></div>{selectedNode&&<DetailModal onClose={()=>setSelected(null)}>{selectedContent&&<ContentDetailPanel selected={selectedContent} onClose={()=>setSelected(null)} onExplore={expandSelected}/>}{selectedNode?.kind!=='content'&&<aside className="entity-detail" aria-label="엔터티 상세 정보"><div className="graph-heading"><h2>상세 정보</h2><button onClick={()=>setSelected(null)} aria-label="상세 정보 닫기">×</button></div><div className="interest-title"><h3>{selectedNode.label}</h3>{selectedNode.kind==='entity'&&<FeedbackButtons key={selectedNode.key} targetType="entity" targetId={selectedNode.id}/>}</div><p>{({PERSON:'인물',GENRE:'장르',WORK:'작품',TOPIC:'주제',KEYWORD:'키워드',PLACE:'장소',TIME_PERIOD:'시대',EVENT:'사건',ORGANIZATION:'기관'} as Record<string,string>)[selectedNode.kind==='entity'?selectedNode.entity_type:selectedNode.kind.toUpperCase()]??({concept:'개념',topic:'주제',era:'시대'} as Record<string,string>)[selectedNode.kind]??selectedNode.kind}</p><button className="detail-explore" onClick={expandSelected}>관련 콘텐츠 탐색</button></aside>}</DetailModal>}</>
}
export default function App(){
 const [theme,setTheme]=useState<'dark'|'light'>(()=>{try{return localStorage.getItem('ce-theme')==='light'?'light':'dark'}catch{return 'dark'}})
 useEffect(()=>{document.documentElement.dataset.theme=theme;try{localStorage.setItem('ce-theme',theme)}catch{/* storage unavailable */}},[theme])
 const [level,setLevel]=useState<PersonalizationLevel>(()=>{try{const v=localStorage.getItem('synapse-level');return v!==null&&/^[0-3]$/.test(v)?Number(v) as PersonalizationLevel:1}catch{return 1}})
 const [root,setRoot]=useState<ContentSummary|null>(null)
 const [profile,setProfile]=useState<Profile|null>(null)
 const [editing,setEditing]=useState(false)
 const [codeCopied,setCodeCopied]=useState(false)
 async function copyParticipantCode(){
  if(!profile?.participant_code)return
  try{
   await navigator.clipboard.writeText(profile.participant_code)
   setCodeCopied(true)
   window.setTimeout(()=>setCodeCopied(false),2000)
  }catch{
   window.prompt('??? ??? ??? ???.',profile.participant_code)
  }
 }
 const [error,setError]=useState(false)
 const [attempt,setAttempt]=useState(0)
 useEffect(()=>{let active=true;bootstrapProfile().then(p=>{if(active){setProfile(p);setError(false);logEvent('session_start')}}).catch(()=>{if(active)setError(true)});return ()=>{active=false}},[attempt])
 return <main className={`workspace ${root&&profile?.completed&&!editing?'workspace-exploring':''}`}><header className="workspace-header"><div className="profile-header"><h1>SYNAPSE</h1><div className="header-actions">{profile?.participant_code&&<button type="button" title="사용자 평가 설문에 입력할 코드입니다. 클릭하여 복사하세요." onClick={()=>void copyParticipantCode()}>참여자 코드: {profile.participant_code} · {codeCopied?'복사 완료':'복사'}</button>}<button type="button" className="theme-toggle" aria-label={theme==='dark'?'화이트 모드로 전환':'다크 모드로 전환'} onClick={()=>setTheme(t=>t==='dark'?'light':'dark')}>{theme==='dark'?'☀ 화이트 모드':'☾ 다크 모드'}</button>{profile?.completed&&!editing&&<button onClick={()=>{if(!root||window.confirm('선호 설정을 변경하면 현재 탐색을 종료합니다. 계속할까요?')){setRoot(null);setEditing(true)}}}>👤 프로필</button>}</div></div></header>{!profile?(error?<div role="alert">사용자 프로필을 불러오지 못했습니다. <button onClick={()=>{setError(false);setAttempt(a=>a+1)}}>다시 시도</button></div>:<SynapseLoading message="SYNAPSE를 준비하고 있어요"/>):!profile.completed||editing?<Onboarding profile={profile} level={level} onSaved={(p,l)=>{setProfile(p);setLevel(l);try{localStorage.setItem('synapse-level',String(l))}catch{/* storage unavailable */}setEditing(false)}} onCancel={editing?()=>setEditing(false):undefined}/>:root?<Exploration key={root.content_key} root={root} level={level} onStart={setRoot} onReset={()=>setRoot(null)}/>:<div className="synapse-home"><div className="synapse-brand"><SynapseMark/><h2>SYNAPSE</h2><p className="brand-tagline">하나의 작품에서, 새로운 발견으로.</p><p className="brand-description">영화 · 드라마 · 도서를 연결하는 새로운 콘텐츠 탐색 경험</p></div><SearchPanel home selectedKey={null} onSelect={setRoot}/></div>}</main>
}
