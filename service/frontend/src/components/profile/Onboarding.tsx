import SynapseLoading from '../SynapseLoading'
import ContentCover from '../ContentCover'
import {useState} from 'react'
import {useQuery} from '@tanstack/react-query'
import {savePreferences,searchFavorites,type Preference,type Profile,type Favorite,type Aspect} from '../../api/profile'
import type { PersonalizationLevel } from '../../types/exploration'
import './Onboarding.css'
const primaryGenres=new Set(['드라마','로맨스','멜로','코미디','액션','모험','범죄','스릴러','미스터리','SF','판타지','공포','가족','역사','전쟁','애니메이션','다큐멘터리'])
const labels:Record<string,string>={movie:'영화',tv:'드라마',book:'도서'}
const key=(p:Preference)=>JSON.stringify([p.preference_type,p.preference_value,p.target_content_type])
const fk=(f:Pick<Favorite,'kind'|'id'>)=>`${f.kind}:${f.id}`
const subtitle=(f:Pick<Favorite,'kind'|'content_type'|'year'>)=>[labels[f.content_type??'']??'작품',f.year].filter(Boolean).join(' · ')
function FavoriteCover({f}:{f:Omit<Favorite,'aspects'>}){
 return <ContentCover small content={{content_id:f.id,content_key:`content:${f.id}`,content_type:f.content_type??'movie',title:f.label,display_title:f.label,original_title:null,release_year:f.year??null,image_url:f.image_url??null,image_source:f.image_source??null,has_image:!!f.has_image}}/>
}
export default function Onboarding({profile,onSaved,onCancel,level}:{profile:Profile;level:PersonalizationLevel;onSaved:(p:Profile,l:PersonalizationLevel)=>void;onCancel?:()=>void}){
 const [copied,setCopied]=useState(false)
 async function copyCode(){
  const code=profile.participant_code
  if(!code)return
  try{await navigator.clipboard.writeText(code);setCopied(true);window.setTimeout(()=>setCopied(false),2000)}catch{window.prompt('참여자 코드를 복사해 주세요.',code)}
 }
 const [strength,setStrength]=useState<PersonalizationLevel>(level)
 const [selected,setSelected]=useState(profile.preferences.filter(p=>p.preference_type!=='exploration_style'&&(p.preference_type!=='topic'||p.preference_value.startsWith('survey:'))))
 const [favorites,setFavorites]=useState<Favorite[]>((profile.favorites??[]).filter(f=>f.kind==='content'))
 const [step,setStep]=useState(0),[input,setInput]=useState(''),[q,setQ]=useState(''),[offset,setOffset]=useState(0)
 const [showGenres,setShowGenres]=useState(false)
 const [busy,setBusy]=useState(false),[error,setError]=useState('')
 const query=useQuery({queryKey:['survey-favorites',q,offset],enabled:!!q&&step===0,queryFn:({signal})=>searchFavorites(q,offset,signal),retry:false})
 const options=[...new Map([...profile.options,...selected].map(p=>[key(p),p])).values()]
 const groups=[{title:'콘텐츠 유형',hint:'평소 즐겨 보는 콘텐츠를 선택해 주세요.',type:'content_type'},{title:'장르',hint:'좋아하는 장르를 선택해 주세요.',type:'genre'},{title:'관심 주제',hint:'관심 있는 이야기를 선택해 주세요.',type:'topic'}]
 async function submit(values:Preference[],works:Favorite[]){
  setBusy(true);setError('')
  try{const result=await savePreferences(values,works);onSaved({...profile,...result},strength)}
  catch{setError('선호 설정을 저장하지 못했습니다. 다시 시도해 주세요.');setBusy(false)}
 }
 function toggleAspect(f:Favorite,a:Aspect){setFavorites(old=>old.map(x=>fk(x)===fk(f)?{...x,aspects:x.aspects.includes(a)?x.aspects.filter(v=>v!==a):[...x.aspects,a]}:x))}
 return <section className="onboarding" aria-label="초기 선호 설정">
 <header className="survey-header"><span className="survey-eyebrow">나만의 탐색</span><h2>어떤 콘텐츠를 좋아하시나요?</h2><p>관심사를 알려주시면 새로운 연결을 발견하는 데 도움이 됩니다.</p></header>
 <div style={{padding:'12px 16px',border:'1px solid currentColor',borderRadius:10,margin:'12px 0'}}>
  <strong>익명 참여자 코드</strong>
  {profile.participant_code?<><div style={{display:'flex',alignItems:'center',gap:12,flexWrap:'wrap',marginTop:8}}><code style={{overflowWrap:'anywhere'}}>{profile.participant_code}</code><button type="button" onClick={()=>void copyCode()}>{copied?'복사 완료':'복사'}</button></div><p className="survey-hint">사용자 평가 설문에 입력하는 코드입니다. 나중에 프로필에서도 확인할 수 있습니다.</p></>:<p role="status">참여자 코드를 불러오지 못했습니다. 페이지를 새로고침해 주세요.</p>}
 </div>
 <nav className="survey-steps" aria-label="설문 단계">{['좋아하는 작품','나의 관심사'].map((v,i)=><button type="button" key={v} disabled={busy} aria-current={step===i?'step':undefined} onClick={()=>setStep(i)}><span>{i+1}</span>{v}</button>)}</nav>
 {step===0?<div className="survey-body"><h3>좋아하는 작품이 있나요?</h3><p className="survey-hint">영화, 드라마, 책의 제목을 검색해 보세요. 최대 10개까지 선택할 수 있어요.</p>
 <form className="survey-search" onSubmit={e=>{e.preventDefault();const next=input.trim();if(next===q&&offset===0)void query.refetch();else {setQ(next);setOffset(0)}}}><input aria-label="작품 제목" placeholder="작품 제목" value={input} maxLength={100} onChange={e=>setInput(e.target.value)} disabled={busy}/><button disabled={busy||!input.trim()}>검색</button></form>
 {q&&<div className="survey-results" aria-live="polite">{query.isPending?<SynapseLoading message="작품을 찾고 있어요" compact/>:query.isError?<p>검색에 실패했습니다. 다시 검색해 주세요.</p>:!query.data?.items.length?<p>검색 결과가 없습니다.</p>:query.data.items.filter(f=>f.kind==='content').map(f=><button type="button" key={fk(f)} disabled={busy||favorites.length>=10||favorites.some(x=>fk(x)===fk(f))} onClick={()=>setFavorites(old=>[...old,{...f,aspects:[]}])}><span className="survey-work-info"><FavoriteCover f={f}/><span><strong>{f.label}</strong><small>{subtitle(f)}</small></span></span><span>{favorites.some(x=>fk(x)===fk(f))?'선택됨':'＋'}</span></button>)}</div>}
 {q&&query.data&&<nav className="survey-pagination" aria-label="작품 검색 페이지"><button type="button" disabled={offset===0||busy} onClick={()=>setOffset(v=>Math.max(0,v-20))}>이전</button><small>{offset/20+1} 페이지</small><button type="button" disabled={!query.data.has_more||offset>=10000||busy} onClick={()=>setOffset(v=>v+20)}>다음</button></nav>}
 <div className="survey-selected-heading"><h3>선택한 작품</h3><span>{favorites.length} / 10</span></div>
 {!favorites.length&&<p className="survey-empty">아직 선택한 작품이 없어요. 선택하지 않고 넘어가도 됩니다.</p>}
 {favorites.map(f=><article className="survey-favorite" key={fk(f)}><div className="survey-favorite-title"><div className="survey-work-info"><FavoriteCover f={f}/><div><strong>{f.label}</strong><small>{subtitle(f)}</small></div></div><button type="button" aria-label={`${f.label} 삭제`} disabled={busy} onClick={()=>setFavorites(old=>old.filter(x=>fk(x)!==fk(f)))}>삭제</button></div>{f.kind==='content'&&<><p>이 작품에서 특별히 좋았던 부분이 있나요?</p><div className="preference-chips">{([...(f.content_type==='book'?[]:[['cast','배우']]),['creator',f.content_type==='book'?'작가':'감독·각본'],['theme','주제'],['era','시대적 배경'],['other','그 외']] as [Aspect,string][]).map(([a,l])=><button type="button" key={a} disabled={busy} aria-pressed={f.aspects.includes(a)} onClick={()=>toggleAspect(f,a)}>{l}</button>)}</div></>}</article>)}
 </div>:<div className="survey-body">{groups.map((g,i)=><fieldset key={g.type} disabled={busy}><legend><span className="question-number">Q{i+1}.</span> {g.title}</legend><p className="survey-hint">{g.hint}</p><div className={`preference-chips ${g.type==='topic'?'survey-topics':''}`}>{[...new Set(options.filter(p=>p.preference_type===g.type).map(p=>p.preference_value))].filter(v=>g.type!=='genre'||showGenres||primaryGenres.has(v)||selected.some(p=>p.preference_type==='genre'&&p.preference_value===v)).map(v=>{const items=options.filter(p=>p.preference_type===g.type&&p.preference_value===v);const active=items.every(p=>selected.some(s=>key(s)===key(p)));return <button key={v} type="button" aria-pressed={active} onClick={()=>setSelected(old=>{const rest=old.filter(s=>!items.some(p=>key(s)===key(p)));return active?rest:[...rest,...items]})}>{labels[v]??v.replace(/^survey:/,'')}{active&&<span aria-hidden="true"> ✓</span>}</button>})}</div>{g.type==='genre'&&<button type="button" style={{marginTop:12}} aria-expanded={showGenres} onClick={()=>setShowGenres(v=>!v)}>{showGenres?'접기':'장르 더 보기'}</button>}</fieldset>)}<fieldset className="strength-options" disabled={busy}><legend><span className="question-number">Q4.</span> 어떤 방식으로 새로운 콘텐츠를 발견하고 싶으신가요?</legend>{([['관계 중심 탐색','내 취향과 관계없이 콘텐츠 간 연결 관계를 중심으로 탐색하고 싶어요.'],['균형 잡힌 탐색','새로운 관계를 발견하면서 내 취향도 조금 반영하고 싶어요.'],['취향을 반영한 탐색','다양한 관계 중에서도 내 관심사와 관련된 콘텐츠를 더 많이 발견하고 싶어요.'],['취향 중심 탐색','관계 기반 탐색을 유지하면서 내 관심사를 적극적으로 반영하고 싶어요.']] as const).map(([title,description],i)=><label key={title} className="strength-option"><input type="radio" name="personalization-level" checked={strength===i} onChange={()=>setStrength(i as PersonalizationLevel)}/><span><strong>{title}</strong><small>{description}</small></span></label>)}<p className="survey-hint">선택한 설정: 개인화 강도 {strength}/3 · 프로필에서 변경 가능</p></fieldset></div>}
 {busy&&<SynapseLoading message="나만의 탐색 환경을 준비하고 있어요" compact/>}{error&&<p role="alert" className="survey-error">{error}</p>}
 <footer className="onboarding-actions"><span className="survey-optional">모든 항목은 선택 사항입니다.</span><div>{onCancel&&<button disabled={busy} onClick={onCancel}>취소</button>}{!profile.completed&&<button disabled={busy} onClick={()=>void submit([],[])}>건너뛰기</button>}{step===1&&<button disabled={busy} onClick={()=>setStep(0)}>이전</button>}<button className="survey-primary" disabled={busy} onClick={()=>step===0?setStep(1):void submit(selected,favorites)}>{busy?'저장 중…':step===0?'다음':profile.completed?'저장':'탐색 시작하기'}</button></div></footer></section>
}
