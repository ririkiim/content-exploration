import { request } from './client'
import { requestRefs } from '../types/relation'
import type { ExplainRequest, ExplainResponse } from '../types/explanation'
export function explainPath(body: ExplainRequest, signal?: AbortSignal) {
  const path = body.paths[0]
  if (body.paths.length !== 1 || path.nodes.length < 2 || path.nodes.length > 11 || path.nodes[0] !== body.root_key || path.hops.length !== path.nodes.length - 1 || new Set(path.nodes).size !== path.nodes.length) throw new Error('Invalid selected path')
  return request<ExplainResponse>('/api/exploration/explain', {body: {...body, paths: [{...path, hops: path.hops.map(hop => ({edge_refs: requestRefs(hop.edge_refs)}))}]}, signal})
}
