import { request } from './client'
import type { ContentDetail, ContentType, SearchResponse } from '../types/content'
export function searchContents(q: string, options: {content_type?: ContentType; limit?: number; offset?: number; signal?: AbortSignal} = {}) {
  const params = new URLSearchParams({q})
  if (options.content_type) params.set('content_type', options.content_type)
  if (options.limit !== undefined) params.set('limit', String(options.limit))
  if (options.offset !== undefined) params.set('offset', String(options.offset))
  return request<SearchResponse>(`/api/contents/search?${params}`, {signal: options.signal})
}
export function getContent(id: number, signal?: AbortSignal) {
  if (!Number.isSafeInteger(id) || id <= 0) throw new Error('Invalid content ID')
  return request<ContentDetail>(`/api/contents/${id}`, {signal})
}
