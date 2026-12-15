import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { request } from '../../api/client'
import { evaluationSessionId } from '../../utils/evaluationSession'
import './FeedbackButtons.css'
type Feedback = 'like' | 'dislike' | 'unlike'
type Result = {feedback: Feedback | null}
export default function FeedbackButtons({targetType,targetId}:{targetType:'content'|'entity';targetId:number}) {
  const client = useQueryClient()
  const key = ['feedback',targetType,targetId] as const
  const query = useQuery({queryKey:key,queryFn:({signal})=>request<Result>(`/api/feedback?target_type=${targetType}&target_id=${targetId}`,{signal}),retry:false,staleTime:0})
  const mutation = useMutation({mutationFn:(feedback:'like'|'unlike')=>request<Result>('/api/feedback',{body:{target_type:targetType,target_id:targetId,session_id:evaluationSessionId(),feedback}}),onSuccess:data=>client.setQueryData(key,data),onError:()=>{void client.invalidateQueries({queryKey:key})}})
  return <div className="feedback-controls" aria-label="선호 평가">
    <button className="interest-heart" type="button" aria-label={query.data?.feedback==='like'?'관심 해제':'관심 등록'} title={query.data?.feedback==='like'?'관심 해제':'관심 등록'} aria-pressed={query.data?.feedback==='like'} disabled={query.isPending||query.isError||mutation.isPending} onClick={()=>mutation.mutate(query.data?.feedback==='like'?'unlike':'like')}><svg viewBox="0 0 24 24" width="23" height="23" aria-hidden="true"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78L12 21.23l8.84-8.84a5.5 5.5 0 0 0 0-7.78Z" fill={query.data?.feedback==='like'?'currentColor':'none'} stroke="currentColor" strokeWidth="1.7"/></svg></button>
    {query.isError&&<p role="alert">평가 상태를 불러오지 못했습니다. <button type="button" onClick={()=>void query.refetch()}>다시 시도</button></p>}
    {mutation.isError&&<p role="alert">저장 결과를 확인하지 못했습니다. 다시 시도해 주세요.</p>}
    {mutation.isPending&&<p role="status">저장 중…</p>}
  </div>
}
