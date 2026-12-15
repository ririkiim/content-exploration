import FeedbackButtons from './FeedbackButtons'
import SynapseLoading from '../SynapseLoading'
import ContentCover from '../ContentCover'
import { useQuery } from '@tanstack/react-query'
import { getContent } from '../../api/contents'
import type { ContentSummary } from '../../types/content'
import { contentSubtitle, genreNames } from '../../utils/contentDisplay'
import styles from './ContentDetailPanel.module.css'
export default function ContentDetailPanel({selected,onClose,onExplore}:{selected:ContentSummary|null;onClose?:()=>void;onExplore?:()=>void}) {
  const query = useQuery({queryKey:['content-detail',selected?.content_id],enabled:selected!==null,queryFn:({signal})=>{if(!selected) throw new Error('No selected content');return getContent(selected.content_id,signal)}})
  const detail=query.data
  return <aside className={styles.panel} aria-label="콘텐츠 상세 정보"><div className={styles.heading}><h2>상세 정보</h2>{onClose&&<button type="button" aria-label="상세 정보 닫기" onClick={onClose}>×</button>}</div>
    {!selected ? <p>검색 결과에서 작품을 선택해 주세요.</p> : query.isPending ? <SynapseLoading message="작품 정보를 불러오고 있어요" compact/> : query.isError ? <div role="alert">상세 조회에 실패했습니다. <button onClick={()=>void query.refetch()}>다시 시도</button></div> : detail && <>
      <ContentCover content={detail}/>
      <div className="interest-title"><h3>{detail.display_title}</h3><FeedbackButtons key={selected.content_id} targetType="content" targetId={selected.content_id}/></div><p>{contentSubtitle(detail,detail.pub_year)}</p>
      {detail.original_title && detail.original_title!==detail.display_title && <p>원제: {detail.original_title}</p>}
      {detail.publisher && <p>출판사: {detail.publisher}</p>}
      {genreNames(detail.genres).length>0 && <p>장르: {genreNames(detail.genres).join(' · ')}</p>}
      <h4>작품 소개</h4><p className={styles.overview}>{detail.overview?.trim() || '등록된 작품 소개가 없습니다.'}</p>
    </>}
    {selected&&onExplore&&<button className="detail-explore" onClick={onExplore}>관련 콘텐츠 탐색</button>}
  </aside>
}
