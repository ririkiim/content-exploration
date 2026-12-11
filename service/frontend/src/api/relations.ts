import { request } from './client'
import { requestRefs } from '../types/relation'
import type { RelationRequest, RelationDetail } from '../types/relation'
export const getRelation = (body: RelationRequest, signal?: AbortSignal) => request<RelationDetail>('/api/relations/detail', {body: {...body, edge_refs: requestRefs(body.edge_refs)}, signal})
