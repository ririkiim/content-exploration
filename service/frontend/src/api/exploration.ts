import { request } from './client'
import type { ExploreRequest, ExploreResponse } from '../types/exploration'
export const explore = (body: ExploreRequest, signal?: AbortSignal) => request<ExploreResponse>('/api/explore', {body, signal})
