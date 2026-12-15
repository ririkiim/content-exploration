export type ContentType = 'movie' | 'tv' | 'book'
export interface ContentSummary {
  content_id: number; content_key: string; content_type: ContentType
  title: string; display_title: string; original_title: string | null
  release_year: number | null; image_url: string | null; image_source: string | null; has_image: boolean
}
export interface ContentDetail extends ContentSummary {
  overview: string | null; genres?: unknown; contributors?: unknown
  representative_edition_id: number | null; representative_isbn13: string | null
  publisher: string | null; pub_year: number | null; description_source: string | null; has_overview: boolean
}
export interface SearchResponse { items: ContentSummary[]; limit: number; offset: number; has_more: boolean }
