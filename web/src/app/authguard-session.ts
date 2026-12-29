import type { UserManager } from 'oidc-client-ts'
import { authGuardUiContext, defaultAuthGuardUiContext } from './authguard-context'
import { useAppStore } from './store'

const callbackPath = '/authguard/oidc/callback'
let sharedSession: Promise<void> | undefined
let manager: UserManager | undefined

export function startSharedSession(issuer: string, applicationId: string): Promise<void> {
  return (sharedSession ??= authenticate(issuer, applicationId).catch((error: unknown) => {
    sharedSession = undefined
    throw error
  }))
}

async function authenticate(issuer: string, applicationId: string) {
  const { UserManager, InMemoryWebStorage, WebStorageStateStore } = await import('oidc-client-ts')
  const authority = new URL(issuer)
  if (authority.protocol !== 'https:' || authority.origin !== issuer) {
    throw new Error('Shared AuthGuard issuer must be an HTTPS origin')
  }
  const redirectUri = window.location.origin + callbackPath
  manager = new UserManager({
    authority: authority.origin,
    client_id: applicationId,
    redirect_uri: redirectUri,
    response_type: 'code',
    scope: 'openid profile api',
    automaticSilentRenew: false,
    loadUserInfo: true,
    userStore: new WebStorageStateStore({ store: new InMemoryWebStorage() }),
    stateStore: new WebStorageStateStore({ store: window.sessionStorage }),
  })
  const discovery = await manager.metadataService.getMetadata()
  if (
    discovery.issuer !== authority.origin ||
    [discovery.authorization_endpoint, discovery.token_endpoint, discovery.userinfo_endpoint].some(
      (endpoint) => !endpoint || new URL(endpoint).origin !== authority.origin,
    )
  ) {
    throw new Error('Shared AuthGuard discovery endpoints do not match the configured issuer')
  }
  if (window.location.pathname !== callbackPath) {
    await manager.signinRedirect({
      state: window.location.pathname + window.location.search + window.location.hash,
    })
    return new Promise<void>(() => {})
  }
  const user = await manager.signinRedirectCallback()
  if (!user.access_token || user.expired || !user.profile.sub) {
    throw new Error('Shared AuthGuard did not return an active USER session')
  }
  const destination =
    typeof user.state === 'string' ? new URL(user.state, window.location.origin) : null
  window.history.replaceState(
    null,
    '',
    destination?.origin === window.location.origin ? destination.href : '/dashboard',
  )
  window.dispatchEvent(new PopStateEvent('popstate'))
  useAppStore.setState({
    authGuardAccessToken: user.access_token,
    authGuard: authGuardUiContext(
      { principal: { principalId: user.profile.sub, trustedClaims: user.profile } },
      {},
    ),
  })
  manager.events.addAccessTokenExpired(() => {
    useAppStore.setState({ authGuardAccessToken: '', authGuard: defaultAuthGuardUiContext })
    window.location.reload()
  })
}

export async function signOutAuthGuard(): Promise<void> {
  if (manager) {
    await manager.removeUser()
    useAppStore.setState({ authGuardAccessToken: '', authGuard: defaultAuthGuardUiContext })
    if (await manager.metadataService.getEndSessionEndpoint()) {
      await manager.signoutRedirect()
      return
    }
    await manager.signinRedirect({ prompt: 'login', state: '/dashboard' })
    return
  }
  const response = await fetch('/auth/logout', { method: 'POST', credentials: 'same-origin' })
  if (!response.ok) throw new Error('Sign-out failed')
  useAppStore.setState({ authGuard: defaultAuthGuardUiContext })
  window.location.assign('/auth/login?return_to=%2Fdashboard')
}
