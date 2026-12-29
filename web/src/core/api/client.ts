import { useAppStore } from '../../app/store'

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly requestId?: string,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

function safeErrorMessage(value: string): string {
  return value
    .replace(/(bearer\s+)[\w.~-]+/gi, '$1[redacted]')
    .replace(/(api[_-]?key["'\s:=]+)[^\s,"'}]+/gi, '$1[redacted]')
    .slice(0, 400)
}

export class ApiClient {
  constructor(private readonly baseUrl = import.meta.env.VITE_API_BASE_URL ?? '') {}

  async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const isFormData = typeof FormData !== 'undefined' && init.body instanceof FormData
    const url = new URL(`${this.baseUrl}${path}`, window.location.origin)
    const headers = new Headers(init.headers)
    if (!headers.has('Accept')) headers.set('Accept', 'application/json')
    if (init.body && !isFormData && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json')
    }
    const accessToken = useAppStore.getState().authGuardAccessToken
    const useAccessToken =
      accessToken && url.origin === window.location.origin && url.pathname.startsWith('/api/')
    if (useAccessToken) headers.set('Authorization', `Bearer ${accessToken}`)
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      credentials: init.credentials ?? 'same-origin',
      headers,
      ...(useAccessToken ? { redirect: 'error' } : {}),
    })
    if (!response.ok) {
      const body = await response.text()
      throw new ApiError(
        safeErrorMessage(body || response.statusText),
        response.status,
        response.headers.get('x-request-id') ?? undefined,
      )
    }
    if (response.status === 204 || response.headers.get('content-length') === '0')
      return undefined as T
    const body = await response.text()
    return body ? (JSON.parse(body) as T) : (undefined as T)
  }
}

export function namespacePath(namespace: string, suffix: string): string {
  return `/api/v1/${encodeURIComponent(namespace)}/${suffix.replace(/^\//, '')}`
}
