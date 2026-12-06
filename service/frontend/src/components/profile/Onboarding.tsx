import {useState} from 'react'
import {savePreferences, type Preference, type Profile} from '../../api/profile'
import './Onboarding.css'
const labels:Record<string,string>={movie:'영화',tv:'드라마',book:'도서',creator:'창작자 중심',performer:'배우 중심',context:'역사·맥락 중심',theme:'주제 중심'}
const groups=[{title:'선호 콘텐츠',type:'content_type',scope:null},{title:'영화 장르',type:'genre',scope:'movie'},{title:'드라마 장르',type:'genre',scope:'tv'},{title:'관심 주제',type:'topic',scope:null},{title:'선호 탐색 방식',type:'exploration_style',scope:null}]
const key=(p:Preference)=>JSON.stringify([p.preference_type,p.preference_value,p.target_content_type])
export default function Onboarding({profile,onSaved,onCancel}:{profile:Profile;onSaved:(p:Profile)=>void;onCancel?:()=>void}){
 const [selected,setSelected]=useState(profile.preferences)
 const [busy,setBusy]=useState(false),[error,setError]=useState('')
 const options=[...new Map([...profile.options,...profile.preferences].map(p=>[key(p),p])).values()]
 async function submit(values:Preference[]){
  setBusy(true);setError('')
  try{const result=await savePreferences(values);onSaved({...profile,...result})}
  catch{setError('선호 설정을 저장하지 못했습니다. 다시 시도해 주세요.');setBusy(false)}
 }
 return <section className="onboarding" aria-label="초기 선호 설정"><h2>어떤 이야기에 관심이 있나요?</h2><p>관심사를 선택하면 탐색 결과에 반영됩니다. 모든 항목은 선택 사항입니다.</p>
 {groups.map(g=><fieldset key={g.title} disabled={busy}><legend>{g.title}</legend><div className="preference-chips">{options.filter(p=>p.preference_type===g.type&&p.target_content_type===g.scope).map(p=>{const active=selected.some(s=>key(s)===key(p));return <button key={key(p)} type="button" aria-pressed={active} disabled={!active&&selected.length>=100} onClick={()=>setSelected(old=>active?old.filter(s=>key(s)!==key(p)):[...old,p])}>{p.preference_type==='content_type'||p.preference_type==='exploration_style'?labels[p.preference_value]??p.preference_value:p.preference_value}</button>})}</div></fieldset>)}
 {error&&<p role="alert">{error}</p>}<div className="onboarding-actions"><button disabled={busy} onClick={()=>void submit(selected)}>{busy?'저장 중…':profile.completed?'저장':'탐색 시작하기'}</button>{!profile.completed&&<button disabled={busy} onClick={()=>void submit([])}>건너뛰기</button>}{onCancel&&<button disabled={busy} onClick={onCancel}>취소</button>}</div></section>
}
