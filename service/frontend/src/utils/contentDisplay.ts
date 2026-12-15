import type { ContentSummary, ContentType } from '../types/content'
export const typeLabels: Record<ContentType, string> = {movie:'영화',tv:'드라마',book:'도서'}
export function contentSubtitle(content: ContentSummary, publicationYear?: number | null) {
  const year = content.content_type === 'book' ? publicationYear : content.release_year
  return typeLabels[content.content_type] + (year == null ? '' : ` · ${year}${content.content_type === 'book' ? '년판' : ''}`)
}
export function genreNames(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return [...new Set(value.flatMap((entry: unknown) => {
    if (typeof entry === 'string') return [entry]
    if (entry && typeof entry === 'object' && 'name' in entry && typeof entry.name === 'string') return [entry.name]
    return []
  }).map(name => name.trim()).filter(Boolean))]
}
