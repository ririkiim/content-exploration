import { useState } from 'react'
import type { ContentSummary } from '../types/content'
import ContentIcon from './ContentIcon'
import './ContentCover.css'
function Cover({content}:{content:ContentSummary}) {
  const [failed,setFailed]=useState(false)
  return content.has_image && content.image_url && !failed ? <img src={content.image_url} alt={`${content.display_title} 포스터 또는 표지`} loading="lazy" referrerPolicy="no-referrer" onError={()=>setFailed(true)}/> : <div className="cover-placeholder" role="img" aria-label="이미지 없음"><ContentIcon kind={content.content_type}/></div>
}
export default function ContentCover({content,small=false}:{content:ContentSummary;small?:boolean}) {
  return <div className={`content-cover${small?' small':''}`}><Cover key={`${content.content_key}:${content.image_url}:${content.has_image}`} content={content}/></div>
}
