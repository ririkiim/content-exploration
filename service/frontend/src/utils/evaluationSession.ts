let session: string | undefined
export function evaluationSessionId(): string {
  if (session) return session
  try { const saved = sessionStorage.getItem('synapse-evaluation-session'); if (saved && /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(saved)) return session = saved } catch { /* storage unavailable */ }
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6]! & 15) | 64;
  bytes[8] = (bytes[8]! & 63) | 128;
  const h = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')
  session = `${h.slice(0,8)}-${h.slice(8,12)}-${h.slice(12,16)}-${h.slice(16,20)}-${h.slice(20)}`
  try { sessionStorage.setItem('synapse-evaluation-session', session) } catch { /* storage unavailable */ }
  return session
}
