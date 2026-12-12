import { request } from './client'
export interface Preference { preference_type: 'content_type'|'genre'|'topic'|'exploration_style'; preference_value: string; target_content_type: 'movie'|'tv'|'book'|null }
export type Aspect='cast'|'creator'|'theme'|'era'|'other'
export interface Favorite {kind:'content';id:number;label:string;content_type?:'movie'|'tv'|'book';year?:number|null;image_url?:string|null;image_source?:string|null;has_image?:boolean;aspects:Aspect[]}
export interface Profile { participant_code?: string; completed: boolean; preferences: Preference[]; options: Preference[]; favorites?:Favorite[] }
let pending: Promise<Profile>|undefined
export function bootstrapProfile(){
  if (!pending) pending=request<Profile>('/api/profile/bootstrap',{body:{}}).finally(()=>{pending=undefined})
  return pending
}
export function savePreferences(preferences: Preference[],favorites:Favorite[]=[]){return request<Pick<Profile,'completed'|'preferences'|'favorites'>>('/api/profile/preferences',{body:{preferences,favorites:favorites.map(({kind,id,aspects})=>({kind,id,aspects}))}})}
export function searchFavorites(q:string,offset:number,signal?:AbortSignal){return request<{items:Omit<Favorite,'aspects'>[];has_more:boolean}>('/api/profile/favorites/search?'+new URLSearchParams({q,offset:String(offset)}),{signal})}
