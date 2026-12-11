import type { EdgeRef } from './relation'
export interface SelectedPath { path_id: string; nodes: string[]; hops: {edge_refs: EdgeRef[]}[] }
export interface ExplainRequest {root_key: string; paths: [SelectedPath]; external_user_key?: string | null; personalize?: boolean}
export interface ExplainResponse {
  prompt_version: string; context_hash: string; provenance_hash: string; personalization_context_hash: string
  generation_source: 'llm'; model: string; cache_status: 'hit' | 'miss' | 'shared'
  explanation: {text: string; tags: string[]; path_refs: string[]; fact_refs: string[]; node_refs: string[]; preference_refs: string[]}
  path: {path_id: string; nodes: string[]; relation_refs: string[]}
  references: {node_registry: Record<string, unknown>; path_registry: Record<string, unknown>; relation_registry: Record<string, unknown>; fact_registry: Record<string, unknown>}
  personalization_requested: boolean; personalization_applied: boolean
  original_generation_metrics: Record<string, unknown>; metrics: Record<string, number>
}
