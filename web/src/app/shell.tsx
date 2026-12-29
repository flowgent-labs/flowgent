import {
  Activity,
  Bot,
  BellRing,
  BrainCircuit,
  ChevronDown,
  CircleGauge,
  LogOut,
  Menu,
  Network,
  Orbit,
  Settings,
  Sparkles,
  Waypoints,
} from 'lucide-react'
import { Suspense, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { NavLink, Outlet } from 'react-router-dom'
import {
  AuthGuardBoundary,
  AuthGuardMenus,
  useAccessNavigation,
  useAuthGuardPreferences,
} from './authguard-access'
import { signOutAuthGuard } from './authguard-session'
import { useAppStore } from './store'
import { namespaceSettingsPath } from './paths'

const globalNav = [
  { to: '/dashboard', label: 'nav.dashboard', icon: CircleGauge },
  { to: '/graph-runs', label: 'nav.runs', icon: Activity },
  { to: '/agent-graphs', label: 'nav.graphs', icon: Waypoints },
  { to: '/memory/namespace', label: 'nav.memory', icon: BrainCircuit },
  { to: '/agents', label: 'nav.agents', icon: Bot },
  { to: '/skills', label: 'nav.skills', icon: Sparkles },
  { to: '/mcps', label: 'nav.mcps', icon: Network },
  { to: '/llms', label: 'nav.llms', icon: BrainCircuit },
  { to: '/notifications', label: 'nav.notifications', icon: BellRing },
]

function BrandMark() {
  return (
    <span className="brand-mark" aria-hidden="true">
      <span />
      <Orbit size={22} />
    </span>
  )
}

export function AppShell() {
  const { t } = useTranslation()
  const [mobileOpen, setMobileOpen] = useState(false)
  const access = useAccessNavigation()
  const authGuardEnabled = useAppStore((state) => state.authGuardEnabled)
  return (
    <div className={`app-shell${access.active ? ' app-shell--access' : ''}`}>
      {!access.active && (
        <aside className="topbar">
          <NavLink to="/dashboard" className="topbar__brand" aria-label={t('app.name')}>
            <BrandMark />
            <div className="brand-copy">
              <strong>{t('app.name')}</strong>
              <span>{t('app.console')}</span>
            </div>
          </NavLink>
          <button
            type="button"
            className="mobile-menu"
            onClick={() => setMobileOpen((value) => !value)}
            aria-label={t('nav.open')}
            aria-expanded={mobileOpen}
          >
            <Menu size={20} />
          </button>
          <nav
            className={`global-nav${mobileOpen ? ' global-nav--open' : ''}`}
            aria-label={t('nav.primary')}
            onClick={() => setMobileOpen(false)}
          >
            {globalNav.map(({ to, label, icon: Icon }) => (
              <NavLink key={to} to={to}>
                <Icon size={16} />
                <span>{t(label)}</span>
              </NavLink>
            ))}
            {authGuardEnabled && (
              <button type="button" onClick={access.enter}>
                {t('nav.accessManagement')}
              </button>
            )}
          </nav>
        </aside>
      )}
      <section className="workspace-shell">
        <header className="utility-bar">
          <AccountMenu />
        </header>
        <main className={access.active ? 'page page--access' : 'page'}>
          <Outlet />
        </main>
      </section>
    </div>
  )
}

function AccountMenu() {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const [signingOut, setSigningOut] = useState(false)
  const [signOutError, setSignOutError] = useState(false)
  const access = useAccessNavigation()
  const preferences = useAuthGuardPreferences()
  const menuRef = useRef<HTMLDivElement>(null)
  const buttonRef = useRef<HTMLButtonElement>(null)
  const namespace = useAppStore((state) => state.namespace)
  const authGuard = useAppStore((state) => state.authGuard)
  const authGuardEnabled = useAppStore((state) => state.authGuardEnabled)
  const displayName = authGuard.displayName || t('header.signedInUser')
  const secondary = authGuard.applicationName || t('app.name')
  const initials = displayName
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((part) => part[0])
    .join('')
    .toUpperCase()
    .slice(0, 2)

  useEffect(() => {
    if (!open) return
    const outside = (event: PointerEvent) =>
      !event.composedPath().includes(menuRef.current as EventTarget) && setOpen(false)
    const key = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setOpen(false)
        buttonRef.current?.focus()
      }
    }
    document.addEventListener('pointerdown', outside)
    document.addEventListener('keydown', key)
    return () => {
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('keydown', key)
    }
  }, [open])

  return (
    <>
      <div className="account" ref={menuRef}>
        <button
          ref={buttonRef}
          type="button"
          className="account__button"
          aria-label={t('header.account')}
          aria-haspopup="menu"
          aria-expanded={open}
          data-testid="account-menu-trigger"
          onClick={() => setOpen((value) => !value)}
        >
          <AccountAvatar logo={authGuard.logo} initials={initials} />
          <span className="account__identity">
            <strong>{displayName}</strong>
            <span data-testid="account-application">{secondary}</span>
          </span>
          <ChevronDown size={15} />
        </button>
        {open && (
          <div className="account-menu" role="menu">
            <div className="account-menu__heading">
              <AccountAvatar logo={authGuard.logo} initials={initials} large />
              <div>
                <strong>{displayName}</strong>
                <span>{secondary}</span>
              </div>
            </div>
            {authGuardEnabled ? (
              <>
                <AuthGuardBoundary>
                  <Suspense fallback={null}>
                    <AuthGuardMenus.language {...preferences} />
                  </Suspense>
                </AuthGuardBoundary>
                <AuthGuardBoundary>
                  <Suspense fallback={null}>
                    <AuthGuardMenus.theme {...preferences} />
                  </Suspense>
                </AuthGuardBoundary>
                <AuthGuardBoundary>
                  <Suspense fallback={null}>
                    <AuthGuardMenus.access
                      {...preferences}
                      authguard_on_access_management={() => {
                        setOpen(false)
                        access.enter()
                      }}
                    />
                  </Suspense>
                </AuthGuardBoundary>
                <AuthGuardBoundary>
                  <Suspense fallback={null}>
                    <AuthGuardMenus.profile
                      {...preferences}
                      authguard_on_profile={() => {
                        setOpen(false)
                        access.profile()
                      }}
                    />
                  </Suspense>
                </AuthGuardBoundary>
              </>
            ) : (
              <WorkspacePreferences />
            )}
            <div className="account-menu__links">
              <NavLink
                role="menuitem"
                to={namespaceSettingsPath(namespace)}
                onClick={() => setOpen(false)}
              >
                <Settings size={16} />
                {t('header.settings')}
              </NavLink>
              {authGuardEnabled && (
                <>
                  <button
                    type="button"
                    role="menuitem"
                    disabled={signingOut}
                    onClick={() => {
                      setSigningOut(true)
                      setSignOutError(false)
                      void signOutAuthGuard()
                        .catch(() => setSignOutError(true))
                        .finally(() => setSigningOut(false))
                    }}
                  >
                    <LogOut size={16} />
                    {t('header.signOut', { defaultValue: 'Sign out' })}
                  </button>
                  {signOutError && <p role="alert">Sign-out failed. Please retry.</p>}
                </>
              )}
            </div>
          </div>
        )}
      </div>
    </>
  )
}

function WorkspacePreferences() {
  const { theme, locale, setTheme, setLocale } = useAppStore()
  return (
    <div className="account-menu__links">
      <div role="group" aria-label="Language">
        {(
          [
            ['en', 'EN'],
            ['zh', '中'],
            ['zh-TW', '繁'],
            ['ja', '日語'],
            ['ko', '한글'],
            ['de', 'DE'],
            ['fr', 'FR'],
          ] as const
        ).map(([value, label]) => (
          <button
            key={value}
            type="button"
            aria-pressed={locale === value}
            onClick={() => setLocale(value)}
          >
            {label}
          </button>
        ))}
      </div>
      <div role="group" aria-label="Theme">
        {(['light', 'dark', 'system'] as const).map((value) => (
          <button
            key={value}
            type="button"
            aria-pressed={theme === value}
            onClick={() => setTheme(value)}
          >
            {value}
          </button>
        ))}
      </div>
    </div>
  )
}

function AccountAvatar({
  logo,
  initials,
  large = false,
}: {
  logo: string
  initials: string
  large?: boolean
}) {
  return (
    <span className={`avatar${large ? ' avatar--large' : ''}`}>
      {logo ? <img src={logo} alt="" data-testid="account-brand-logo" /> : initials || 'FG'}
    </span>
  )
}
