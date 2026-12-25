import { shallowRef } from 'vue'

export interface SessionInfo {
  user: { id: string; username: string; can_enroll_agents?: boolean }
  csrf_token: string
  expires_at: string
}

export interface ErrorBody {
  code: string
  message: string
  details?: Record<string, unknown>
}

export class ApiError extends Error {
  constructor(public status: number, public body: ErrorBody) {
    super(body.message)
  }
}

export const session = shallowRef<SessionInfo | null>(null)

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const method = (init.method ?? 'GET').toUpperCase()
  const headers = new Headers(init.headers)
  if (session.value && !['GET', 'HEAD', 'OPTIONS'].includes(method)) {
    headers.set('X-CSRF-Token', session.value.csrf_token)
  }
  const response = await fetch('/api/v1' + path, { ...init, headers, credentials: 'same-origin', cache: 'no-store' })
  if (!response.ok) {
    if (response.status === 401) session.value = null
    let body: ErrorBody
    try {
      body = await response.json() as ErrorBody
    } catch {
      body = { code: 'http_error', message: 'Сервер вернул ошибку' }
    }
    throw new ApiError(response.status, body)
  }
  if (response.status === 204) return undefined as T
  return await response.json() as T
}

export async function getSession(): Promise<SessionInfo | null> {
  try {
    session.value = await api<SessionInfo>('/session')
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 401) throw error
  }
  return session.value
}

export async function signIn(username: string, password: string): Promise<void> {
  session.value = await api<SessionInfo>('/session', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
}

export async function signOut(): Promise<void> {
  await api<void>('/session', { method: 'DELETE' })
  session.value = null
}

export function errorWithContext(body: ErrorBody): string {
  const details = body.details
  const blockers = Array.isArray(details?.blocking_job_ids) ? details.blocking_job_ids : []
  const context = [details?.relative_path, details?.reason, details?.job_id, ...blockers]
    .filter(value => typeof value === 'string').join(' · ')
  return context ? `${body.message} (${context})` : body.message
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 409) return errorWithContext(error.body)
    if (error.status === 401) return 'Не удалось подтвердить учётные данные.'
    return error.message
  }
  return 'Нет связи с сервером. Попробуйте ещё раз.'
}
