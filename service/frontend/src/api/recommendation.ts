import { request } from './client'
import type { ExploreRequest } from '../types/exploration'
import type { ContentSummary } from '../types/content'
export type Recommendation = {content:ContentSummary;reason:string;source:'ai';start_new_exploration:boolean;prompt_version:string}
export type RecommendationResponse = {status:'ok'|'unavailable'|'not_offered';recommendation:Recommendation|null;cache_hit?:boolean}
export const recommendationStatus = (signal?:AbortSignal) => request<{enabled:boolean}>('/api/ai-recommendation/status',{signal})
export const recommend = (body:ExploreRequest,signal?:AbortSignal) => request<RecommendationResponse>('/api/ai-recommendation',{body,signal})
