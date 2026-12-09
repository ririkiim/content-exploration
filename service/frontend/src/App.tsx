import PathExplanation from './components/PathExplanation'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import type { ContentSummary } from './types/content'
import type { PersonalizationLevel } from './types/exploration'
import { explore } from './api/exploration'
import SearchPanel from './components/search/SearchPanel'
import ContentDetailPanel from './components/detail/ContentDetailPanel'
import InitialGraph from './components/graph/InitialGraph'
import { createSession, selectNode, selectRoute, mergeCandidates, expansionKey, toggleBranch, MAX_HOPS, MAX_NODES, MAX_EDGES, type Session } from './utils/graphSession'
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
 const current=useRef(session), pending=useRef<AbortController|null>(null)
 const [focusRequest,setFocusRequest]=useState({key:root.content_key,serial:0})
 function focus(key:string){setFocusRequest(p=>({key,serial:p.serial+1}))}
 const [selected,setSelected]=useState<string|null>(null)
 const [showLabels,setShowLabels]=useState(true)
 const selectedNode=selected?session.nodes[selected]?.node:undefined
 const selectedContent:ContentSummary|null=selectedNode?.kind==='content'?{content_id:selectedNode.id,content_key:selectedNode.key,content_type:selectedNode.content_type,title:selectedNode.title,display_title:selectedNode.display_title,original_title:null,release_year:selectedNode.release_year,image_url:selectedNode.image_url,image_source:selectedNode.image_source,has_image:selectedNode.has_image}:null
 const [status,setStatus]=useState('노드를 클릭해 상세 정보를 확인하고 탐색 버튼으로 확장하세요.')
 const [failed,setFailed]=useState(false)
 const [loading,setLoading]=useState(false)
 useEffect(()=>()=>pending.current?.abort(),[])
 function update(next:Session){current.current=next;setSession(next)}
 function cancel(){pending.current?.abort();pending.current=null;setLoading(false);setFailed(false)}
 async function expand(next:Session){
  const key=next.active.nodes.at(-1)!, n=next.nodes[key]
  if(!n)return
  if(next.active.hops.length>=MAX_HOPS||n.terminal){setStatus('더 이상 확장할 수 없습니다.');return}
  if(next.expanded.includes(expansionKey(next.active))){setStatus('기존 탐색 결과를 유지합니다.');return}
  if(Object.keys(next.nodes).length>=MAX_NODES||next.edges.length>=MAX_EDGES){setStatus('세션 그래프 제한에 도달했습니다.');return}
  const controller=new AbortController();pending.current=controller;setLoading(true);setStatus('관계 불러오는 중…')
  try{
   const response=await explore({path:next.active.nodes,visited_node_keys:next.visited,personalization_level:level},controller.signal)
   if(controller.signal.aborted||pending.current!==controller)return
   if(JSON.stringify(response.path)!==JSON.stringify(next.active.nodes))throw new Error('Path mismatch')
   const merged=mergeCandidates(current.current,next.active,response.candidates);update(merged)
   setStatus(merged.edges.length===next.edges.length?'표시할 새로운 관계 후보가 없습니다.':'노드를 선택해 탐색을 이어가세요.')
  }catch{if(!controller.signal.aborted&&pending.current===controller){setFailed(true);setStatus('관계 조회 실패')}}
  finally{if(pending.current===controller){pending.current=null;setLoading(false)}}
 }
 function expandSelected(){
  setSelected(null);focus(current.current.active.nodes.at(-1)!);void expand(current.current)
 }
 function selectGraph(key:string){
  if(pending.current&&current.current.active.nodes.at(-1)===key)return
  cancel();const next=selectNode(current.current,key);update(next);setSelected(key)
  setStatus('상세 정보를 확인한 뒤 탐색 버튼을 누르세요.')
 }
 function showInfo(key:string){
  if(current.current.active.nodes.at(-1)===key)setSelected(key)
 }
 const activeKey=session.active.nodes.at(-1)!, routeOptions=session.routes.filter(r=>r.nodes.at(-1)===activeKey), hasChildren=session.edges.some(e=>e.source===activeKey)
 return <><div className="explore-toolbar"><SearchPanel compact selectedKey={activeKey} onSelect={content=>{if(content.content_key!==root.content_key&&window.confirm('현재 탐색을 종료하고 새 작품에서 시작할까요?'))onStart(content)}}/><button onClick={onReset}>새로운 탐색</button></div><div className="workspace-body"><section className="graph-panel" aria-label="관계 탐색"><div className="graph-heading"><h2>관계 탐색</h2><label><input type="checkbox" checked={showLabels} onChange={e=>setShowLabels(e.target.checked)}/> 관계 유형 표시</label><span>{session.active.hops.length}/10-hop · 노드 {Object.keys(session.nodes).length}/150</span></div><div className="graph-status" aria-live="polite">{status} {failed&&<button onClick={()=>{setFailed(false);void expand(current.current)}}>다시 시도</button>} {hasChildren&&<button disabled={loading} onClick={()=>{update(toggleBranch(current.current,activeKey));setSelected(null)}}>{session.collapsed.includes(activeKey)?'가지 펼치기':'가지 접기'}</button>}</div><InitialGraph showLabels={showLabels} focusRequest={focusRequest} session={session} onSelect={selectGraph} onInfo={showInfo} onPaneClick={()=>setSelected(null)}/></section></div>{selectedNode&&<DetailModal onClose={()=>setSelected(null)}>{selectedContent&&<ContentDetailPanel selected={selectedContent} onClose={()=>setSelected(null)} onExplore={expandSelected}/>}{selectedNode?.kind!=='content'&&<aside className="entity-detail" aria-label="엔터티 상세 정보"><div className="graph-heading"><h2>상세 정보</h2><button onClick={()=>setSelected(null)} aria-label="상세 정보 닫기">×</button></div><h3>{selectedNode.label}</h3><p>{({PERSON:'인물',GENRE:'장르',WORK:'작품',TOPIC:'주제',KEYWORD:'키워드',PLACE:'장소',TIME_PERIOD:'시대',EVENT:'사건',ORGANIZATION:'기관'} as Record<string,string>)[selectedNode.kind==='entity'?selectedNode.entity_type:selectedNode.kind.toUpperCase()]??({concept:'개념',topic:'주제',era:'시대'} as Record<string,string>)[selectedNode.kind]??selectedNode.kind}</p><button className="detail-explore" onClick={expandSelected}>관련 콘텐츠 탐색</button></aside>}</DetailModal>}<footer className="path-bar"><div className="path-bar-heading"><span>현재 탐색 경로</span><PathExplanation key={JSON.stringify(session.active)} route={session.active} labels={session.active.nodes.map(k=>session.nodes[k]?.node.label??k)}/></div>{routeOptions.length>1&&<label>연결 경로 선택 <select value={expansionKey(session.active)} onChange={event=>{const route=routeOptions.find(r=>expansionKey(r)===event.target.value);if(route){cancel();const next=selectRoute(current.current,route);update(next);focus(next.active.nodes.at(-1)!);setSelected(next.active.nodes.at(-1)??null)}}}>{routeOptions.map(r=><option key={expansionKey(r)} value={expansionKey(r)}>{r.nodes.map(k=>session.nodes[k]?.node.label).join(' → ')}</option>)}</select></label>}<div>{session.active.nodes.map((key,i)=><span key={key}>{i>0?' → ':''}<button aria-current={key===activeKey?'step':undefined} onClick={()=>{cancel();const s=current.current;update(selectRoute(s,{nodes:s.active.nodes.slice(0,i+1),hops:s.active.hops.slice(0,i)}));focus(key);setSelected(null);setStatus('이전 탐색 경로로 이동했습니다.')}}>{session.nodes[key]?.node.label}</button></span>)}</div></footer></>
}
export default function App(){
 const [theme,setTheme]=useState<'dark'|'light'>(()=>{try{return localStorage.getItem('ce-theme')==='light'?'light':'dark'}catch{return 'dark'}})
 useEffect(()=>{document.documentElement.dataset.theme=theme;try{localStorage.setItem('ce-theme',theme)}catch{/* storage unavailable */}},[theme])
 const [level,setLevel]=useState<PersonalizationLevel>(()=>{try{const v=localStorage.getItem('synapse-level');return v!==null&&/^[0-3]$/.test(v)?Number(v) as PersonalizationLevel:1}catch{return 1}})
 const [root,setRoot]=useState<ContentSummary|null>(null)
 const [profile,setProfile]=useState<Profile|null>(null)
 const [editing,setEditing]=useState(false)
 const [error,setError]=useState(false)
 const [attempt,setAttempt]=useState(0)
 useEffect(()=>{let active=true;bootstrapProfile().then(p=>{if(active){setProfile(p);setError(false)}}).catch(()=>{if(active)setError(true)});return ()=>{active=false}},[attempt])
 return <main className={`workspace ${root&&profile?.completed&&!editing?'workspace-exploring':''}`}><header className="workspace-header"><div className="profile-header"><h1>SYNAPSE</h1><div className="header-actions"><button type="button" className="theme-toggle" aria-label={theme==='dark'?'화이트 모드로 전환':'다크 모드로 전환'} onClick={()=>setTheme(t=>t==='dark'?'light':'dark')}>{theme==='dark'?'☀ 화이트 모드':'☾ 다크 모드'}</button>{profile?.completed&&!editing&&<button onClick={()=>{if(!root||window.confirm('선호 설정을 변경하면 현재 탐색을 종료합니다. 계속할까요?')){setRoot(null);setEditing(true)}}}>👤 프로필</button>}</div></div></header>{!profile?(error?<div role="alert">사용자 프로필을 불러오지 못했습니다. <button onClick={()=>{setError(false);setAttempt(a=>a+1)}}>다시 시도</button></div>:<p>사용자 프로필 불러오는 중…</p>):!profile.completed||editing?<Onboarding profile={profile} level={level} onSaved={(p,l)=>{setProfile(p);setLevel(l);try{localStorage.setItem('synapse-level',String(l))}catch{/* storage unavailable */}setEditing(false)}} onCancel={editing?()=>setEditing(false):undefined}/>:root?<Exploration key={root.content_key} root={root} level={level} onStart={setRoot} onReset={()=>setRoot(null)}/>:<div className="synapse-home"><div className="synapse-brand"><h2>SYNAPSE</h2></div><SearchPanel home selectedKey={null} onSelect={setRoot}/></div>}</main>
}
