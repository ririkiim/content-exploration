export interface EdgeRef { table: 'public.content_entity'; id: number }
export interface CandidateEdgeRef extends EdgeRef { original_entity_id: number }
export interface RelationRequest { from_key: string; to_key: string; edge_refs: EdgeRef[] }
export interface RelationDetail {
  version: string; provider_scope: string; generation_source: 'rule_based'
  from_key: string; to_key: string; direction: string
  nodes: Record<string, Record<string, unknown>>
  relations: { role: string; role_label: string; explanation: string; short_description: string; edge_refs: EdgeRef[]; edges: Record<string, unknown>[] }[]
  metrics: Record<string, unknown>
}
export function requestRefs(refs: readonly EdgeRef[]): EdgeRef[] {
  const result = new Map<number, EdgeRef>()
  for (const ref of refs) {
    if (ref.table !== 'public.content_entity' || !Number.isSafeInteger(ref.id) || ref.id <= 0) throw new Error('Invalid edge reference')
    result.set(ref.id, { table: ref.table, id: ref.id })
  }
  if (!result.size || result.size > 64) throw new Error('Invalid edge reference count')
  return [...result.values()].sort((a,b) => a.id-b.id)
}
