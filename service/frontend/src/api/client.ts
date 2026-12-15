export class ApiError extends Error {
  readonly status: number
  readonly detail: unknown
  constructor(status: number, detail: unknown) {
    super(typeof detail === 'string' ? detail : `API request failed (${status})`)
    this.name = 'ApiError'; this.status = status; this.detail = detail
  }
}
export async function request<T>(path: string, options: {body?: unknown; signal?: AbortSignal} = {}): Promise<T> {
  const response = await fetch(path, {method: options.body === undefined ? 'GET' : 'POST', signal: options.signal,
    headers: options.body === undefined ? {Accept:'application/json'} : {Accept:'application/json','Content-Type':'application/json'},
    body: options.body === undefined ? undefined : JSON.stringify(options.body)})
  const text = await response.text()
  let data: unknown
  try { data = JSON.parse(text) } catch { throw new ApiError(response.status, 'Invalid JSON response') }
  if (!response.ok) throw new ApiError(response.status, data && typeof data === 'object' && 'detail' in data ? data.detail : data)
  return data as T
}
