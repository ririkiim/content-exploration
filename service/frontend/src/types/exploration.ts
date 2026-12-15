import type { ContentType } from './content'
import type { CandidateEdgeRef } from './relation'
export type PersonalizationLevel = 0 | 1 | 2 | 3
interface NodeBase { key: string; id: number; label: string; image_url: string | null; image_source: string | null; has_image: boolean }
export type GraphNode = NodeBase & ({kind: 'content'; content_type: ContentType; title: string; display_title: string; release_year: number | null} | {kind: 'entity'; entity_type: string}) | (Omit<NodeBase, 'id'> & {kind: 'concept' | 'topic' | 'era'; id: number | string})
export interface CandidateRelation {
  role: string; role_label: string; direction: string; edge_refs: CandidateEdgeRef[]
  canonical_entity_id?: number; work_ids?: number[]; fact_status: string; evidence_status: string
  relation_basis: string; next_hop_eligible: boolean; score: number; short_description: string
  billing_source?: string | null; billing_order?: number | null; idf?: number
}
export interface Candidate {
  node: GraphNode; from_key: string; depth: number; provider: 'structured' | 'contextual'
  score: {raw: number; calibrated: number | null; version: string; features: Record<string, unknown>; base: number; personalization: number; ranking: number; final: number; personalization_alpha: number; personalization_version: string; personalization_features: Record<string, unknown>; direct_interest: unknown}
  relations: CandidateRelation[]; is_expandable: boolean; terminal_reason: string | null
  source_content_type: ContentType | null; diversity_group: string
  selection: {rank: number; baseline_member: boolean; personalization_level: PersonalizationLevel}
}
export interface ExploreRequest {path: string[]; visited_node_keys?: string[]; external_user_key?: string | null; personalization_level?: PersonalizationLevel}
export interface ExploreResponse {
  path: string[]; current_key: string; current_depth: number; max_hops: number; visited_node_keys: string[]
  provider_scope: string; personalized: boolean; personalization_level: PersonalizationLevel; effective_personalization_level: PersonalizationLevel
  selection_metrics: Record<string, number>; pool_count: number; candidate_count: number; eligible_candidate_count: number; candidates: Candidate[]; terminal_reason: string | null
}
