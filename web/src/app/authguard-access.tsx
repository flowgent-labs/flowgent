import { Component, lazy, Suspense, type ReactNode } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import type { authguard_remote_props, authguard_ui_props } from 'authguard/AccessManagement'
import { LoadingState } from '../shared/components/ui'
import { useAppStore, type Locale } from './store'

const AccessManagement = lazy(() => import('authguard/AccessManagement'))
export const AuthGuardMenus = {
  language: lazy(() => import('authguard/LanguageMenuItem')),
  theme: lazy(() => import('authguard/ThemeMenuItem')),
  access: lazy(() => import('authguard/AccessManagementMenuItem')),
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
  const active = location.pathname.startsWith('/access-management')
  const previous = (location.state as { returnTo?: unknown } | null)?.returnTo
  const returnTo =
    typeof previous === 'string' &&
    previous.startsWith('/') &&
    !previous.startsWith('//') &&
    !previous.startsWith('/access-management')
      ? previous
      : '/dashboard'
  return {
    active,
    enter: () =>
      navigate('/access-management', {
        state: {
          returnTo: active ? returnTo : location.pathname + location.search + location.hash,
        },
      }),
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

export function AuthGuardAccessPage() {
  const preferences = useAuthGuardPreferences()
  const { leave } = useAccessNavigation()
  const props: authguard_remote_props = { ...preferences, authguard_on_return: leave }
  return (
    <AuthGuardBoundary onReturn={leave}>
      <Suspense fallback={<LoadingState rows={6} />}>
        <AccessManagement {...props} />
      </Suspense>
    </AuthGuardBoundary>
  )
}
