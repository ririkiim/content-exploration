export type EdgeRef = { table: 'public.content_entity'; id: number } | { table: 'graph_store_v1.edge'; id: string }
export type CandidateEdgeRef = EdgeRef & { original_entity_id?: number }
export interface RelationRequest { from_key: string; to_key: string; edge_refs: EdgeRef[] }
export interface RelationDetail {
  version: string; provider_scope: string; generation_source: 'rule_based'
  from_key: string; to_key: string; direction: string
  nodes: Record<string, Record<string, unknown>>
  relations: { role: string; role_label: string; explanation: string; short_description: string; edge_refs: EdgeRef[]; edges: Record<string, unknown>[] }[]
  metrics: Record<string, unknown>
}
export function requestRefs(refs: readonly EdgeRef[]): EdgeRef[] {
  const result = new Map<string, EdgeRef>()
  for (const ref of refs) {
    if (ref.table === 'public.content_entity') {
      if (!Number.isSafeInteger(ref.id) || ref.id <= 0) throw new Error('Invalid structured edge reference')
    } else if (ref.table === 'graph_store_v1.edge') {
      if (typeof ref.id !== 'string' || !ref.id.trim() || ref.id.length > 4096) throw new Error('Invalid contextual edge reference')
    } else throw new Error('Invalid edge table')
    result.set(JSON.stringify([ref.table, ref.id]), { table: ref.table, id: ref.id } as EdgeRef)
  }
  if (!result.size || result.size > 64) throw new Error('Invalid edge reference count')
  return [...result.values()].sort((a,b) => a.table.localeCompare(b.table) || (typeof a.id === 'number' && typeof b.id === 'number' ? a.id-b.id : String(a.id).localeCompare(String(b.id))))
}
