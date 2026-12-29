import { useAppStore } from './store'

export const RUNTIME_CONFIG_URL = '/runtime-config.json'

export type RuntimeConfigRequest = (
  input: RequestInfo | URL,
  init?: RequestInit,
) => Promise<Response>

interface RuntimeConfig {
  authguardEnabled: boolean
  authguardIssuer: string
  authguardApplicationId: string
  defaultNamespace: string
}

function parseRuntimeConfig(value: unknown): RuntimeConfig {
  if (
    typeof value !== 'object' ||
    value === null ||
    !('defaultNamespace' in value) ||
    typeof value.defaultNamespace !== 'string' ||
    !value.defaultNamespace.trim()
  ) {
    throw new Error('Flowgent runtime config has no defaultNamespace')
  }
  const authguardEnabled = 'authguardEnabled' in value && value.authguardEnabled === true
  const authguardIssuer =
    'authguardIssuer' in value && typeof value.authguardIssuer === 'string'
      ? value.authguardIssuer
      : ''
  const authguardApplicationId =
    'authguardApplicationId' in value && typeof value.authguardApplicationId === 'string'
      ? value.authguardApplicationId
      : ''
  if (authguardEnabled && (!authguardIssuer || !authguardApplicationId)) {
    throw new Error('Flowgent runtime config requires the AuthGuard issuer and Application ID')
  }
  return {
    defaultNamespace: value.defaultNamespace.trim(),
    authguardEnabled,
    authguardIssuer,
    authguardApplicationId,
  }
}

export async function applyRuntimeConfig(request: RuntimeConfigRequest) {
  const response = await request(RUNTIME_CONFIG_URL, {
    cache: 'no-store',
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  })
  if (!response.ok) {
    throw new Error(`Flowgent runtime config failed: HTTP ${response.status}`)
  }
  const config = parseRuntimeConfig(await response.json())
  useAppStore.getState().setRuntimeNamespace(config.defaultNamespace)
  useAppStore.setState({ authGuardEnabled: config.authguardEnabled })
  return config
}
