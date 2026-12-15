import {logEvent,type EvaluationContext} from '../../utils/evaluationLog'
import SynapseLoading from '../SynapseLoading'
import ContentCover from '../ContentCover'
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { searchContents } from '../../api/contents'
import type { ContentSummary } from '../../types/content'
import { contentSubtitle, typeLabels } from '../../utils/contentDisplay'
import styles from './SearchPanel.module.css'
const PAGE_SIZE = 20
const filters = ['all','movie','tv','book'] as const
type Filter = typeof filters[number]
export default function SearchPanel({selectedKey,onSelect,compact=false,home=false,evaluationContext}:{selectedKey:string|null;onSelect:(content:ContentSummary)=>void;compact?:boolean;home?:boolean;evaluationContext?:EvaluationContext}) {
  const [open,setOpen] = useState(!compact)
  const [input,setInput] = useState('')
  const [search,setSearch] = useState<{q:string;filter:Filter;offset:number}>({q:'',filter:'all',offset:0})
  const query = useQuery({queryKey:['contents',search],enabled:!!search.q,queryFn:({signal})=>searchContents(search.q,{content_type:search.filter==='all'?undefined:search.filter,limit:PAGE_SIZE,offset:search.offset,signal})})
  return <section className={compact?styles.compact:home?styles.home:styles.panel} aria-label="콘텐츠 검색">
    <form className={styles.form} onSubmit={event=>{event.preventDefault(); setOpen(true); const q=input.trim(); if(q)logEvent('search',{...evaluationContext,metadata:{query:q,filter:search.filter}}); if(q===search.q && search.offset===0 && q) void query.refetch(); else setSearch(previous=>({...previous,q,offset:0}))}}>
      <label htmlFor="content-search">콘텐츠 검색</label>
      <div className={styles.inputRow}><select aria-label="콘텐츠 유형" value={search.filter} onChange={event=>{setOpen(true);setSearch(previous=>({...previous,filter:event.target.value as Filter,offset:0}))}}>{filters.map(filter=><option key={filter} value={filter}>{filter==='all'?'전체':typeLabels[filter]}</option>)}</select><input id="content-search" value={input} maxLength={100} placeholder="작품 제목을 입력하세요" onChange={event=>setInput(event.target.value)}/><button type="submit" disabled={!input.trim()}>검색</button></div>
    </form>
    {open && <div className={compact?styles.dropdown:undefined}>{compact && <button type="button" onClick={()=>setOpen(false)}>검색 결과 닫기</button>}{!search.q ? (home?null:<p role="status">탐색할 작품을 검색해 주세요.</p>) : query.isPending ? <SynapseLoading message="작품을 찾고 있어요" compact/> : query.isError ? <div role="alert">검색에 실패했습니다. <button onClick={()=>void query.refetch()}>다시 시도</button></div> : query.data && <>
      <p role="status">‘{search.q}’ 검색 결과 · {query.data.items.length}건 (현재 페이지)</p>
      {query.data.items.length===0 ? <p>검색 결과가 없습니다.</p> : <ul className={styles.results}>{query.data.items.map(content=><li key={content.content_key}><button type="button" aria-pressed={selectedKey===content.content_key} onClick={()=>{logEvent('search_select',{...evaluationContext,target_key:content.content_key,metadata:{query:search.q,filter:search.filter,content_type:content.content_type}});onSelect(content);if(compact)setOpen(false)}}><ContentCover content={content} small/><span className={styles.resultText}><strong>{content.display_title}</strong><span>{contentSubtitle(content)}</span></span></button></li>)}</ul>}
      <nav className={styles.pagination} aria-label="검색 결과 페이지"><button disabled={search.offset===0} onClick={()=>setSearch(previous=>({...previous,offset:Math.max(0,previous.offset-PAGE_SIZE)}))}>이전</button><span>{Math.floor(search.offset/PAGE_SIZE)+1} 페이지</span><button disabled={!query.data.has_more || search.offset+PAGE_SIZE>10000} onClick={()=>setSearch(previous=>({...previous,offset:previous.offset+PAGE_SIZE}))}>다음</button></nav>
    </>}</div>}
  </section>
}
