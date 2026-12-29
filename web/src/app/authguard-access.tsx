import { Component, lazy, Suspense, type ReactNode } from 'react'
import { Navigate, useLocation, useNavigate } from 'react-router-dom'
import type { authguard_remote_props, authguard_ui_props } from 'authguard/AccessManagement'
import { LoadingState } from '../shared/components/ui'
import { useAppStore, type Locale } from './store'
import { loadAuthGuardModule } from './authguard-runtime'

const AccessManagement = lazy(() =>
  loadAuthGuardModule<typeof import('authguard/AccessManagement')>('AccessManagement'),
)
const Profile = lazy(() => loadAuthGuardModule<typeof import('authguard/Profile')>('Profile'))
export const AuthGuardMenus = {
  language: lazy(() =>
    loadAuthGuardModule<typeof import('authguard/LanguageMenuItem')>('LanguageMenuItem'),
  ),
  theme: lazy(() => loadAuthGuardModule<typeof import('authguard/ThemeMenuItem')>('ThemeMenuItem')),
  access: lazy(() =>
    loadAuthGuardModule<typeof import('authguard/AccessManagementMenuItem')>(
      'AccessManagementMenuItem',
    ),
  ),
  profile: lazy(() =>
    loadAuthGuardModule<typeof import('authguard/ProfileMenuItem')>('ProfileMenuItem'),
  ),
}

const locales: Record<Locale, NonNullable<authguard_ui_props['authguard_locale']>> = {
  en: 'en_US',
  zh: 'zh_CN',
  'zh-TW': 'zh_TW',
  ja: 'ja_JP',
  ko: 'ko_KR',
  de: 'de_DE',
  fr: 'fr_FR',
}

export function useAuthGuardPreferences(): authguard_ui_props {
  const { locale, theme, setLocale, setTheme } = useAppStore()
  return {
    authguard_locale: locales[locale],
    authguard_theme: theme,
    authguard_on_locale_change: (value) => {
      const entry = Object.entries(locales).find(([, remote]) => remote === value)
      if (entry) setLocale(entry[0] as Locale)
    },
    authguard_on_theme_change: setTheme,
  }
}

export function useAccessNavigation() {
  const location = useLocation()
  const navigate = useNavigate()
  const enabled = useAppStore((state) => state.authGuardEnabled)
  const remotePath = (path: string) =>
    path === '/employee-profile' ||
    path === '/access-management' ||
    path.startsWith('/access-management/')
  const active = enabled && remotePath(location.pathname)
  const previous = (location.state as { returnTo?: unknown } | null)?.returnTo
  const returnTo =
    typeof previous === 'string' &&
    previous.startsWith('/') &&
    !previous.startsWith('//') &&
    !remotePath(previous)
      ? previous
      : '/dashboard'
  const enter = (path: string) =>
    navigate(path, {
      state: {
        returnTo: active ? returnTo : location.pathname + location.search + location.hash,
      },
    })
  return {
    active,
    enter: () => enter('/access-management'),
    profile: () => enter('/employee-profile'),
    leave: () => navigate(returnTo),
  }
}

export class AuthGuardBoundary extends Component<
  {
    children: ReactNode
    onReturn?: () => void
  },
  { failed: boolean }
> {
  state = { failed: false }
  static getDerivedStateFromError() {
    return { failed: true }
  }
  render() {
    if (!this.state.failed) return this.props.children
    return (
      <div role="alert" className="authguard-load-error">
        <p>Access Management is temporarily unavailable.</p>
        {this.props.onReturn && <button onClick={this.props.onReturn}>Back to workspace</button>}
      </div>
    )
  }
}

export function AuthGuardAccessPage({ profile = false }: { profile?: boolean }) {
  const preferences = useAuthGuardPreferences()
  const { leave } = useAccessNavigation()
  const enabled = useAppStore((state) => state.authGuardEnabled)
  const token = useAppStore((state) => state.authGuardAccessToken)
  if (!enabled) return <Navigate to="/dashboard" replace />
  const props: authguard_remote_props = {
    ...preferences,
    authguard_on_return: leave,
    authguard_access_token: token || undefined,
  }
  return (
    <AuthGuardBoundary onReturn={leave}>
      <Suspense fallback={<LoadingState rows={6} />}>
        {profile ? <Profile {...props} /> : <AccessManagement {...props} />}
      </Suspense>
    </AuthGuardBoundary>
  )
}
