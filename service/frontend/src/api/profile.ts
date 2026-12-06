import { request } from './client'
export interface Preference { preference_type: 'content_type'|'genre'|'topic'|'exploration_style'; preference_value: string; target_content_type: 'movie'|'tv'|'book'|null }
export interface Profile { completed: boolean; preferences: Preference[]; options: Preference[] }
let pending: Promise<Profile>|undefined
export function bootstrapProfile(){
  if (!pending) pending=request<Profile>('/api/profile/bootstrap',{body:{}}).finally(()=>{pending=undefined})
  return pending
}
export function savePreferences(preferences: Preference[]){return request<Pick<Profile,'completed'|'preferences'>>('/api/profile/preferences',{body:{preferences}})}
