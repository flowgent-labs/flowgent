import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { AppShell } from './shell'
import { AuthGuardAccessPage } from './authguard-access'
import { useAppStore } from './store'

vi.mock('./authguard-runtime', () => ({
  loadAuthGuardModule: () => import('../test/authguard-remote'),
}))

afterEach(() => {
  useAppStore.setState({
    authGuardEnabled: false,
    authGuard: {
      principalId: '',
      displayName: '',
      applicationName: 'Flowgent',
      logo: '',
    },
  })
})

describe('AppShell account experience', () => {
  it('keeps the branded header and restores the workspace after Access Management', async () => {
    useAppStore.setState({
      authGuardEnabled: true,
      authGuard: {
        principalId: 'P_admin',
        displayName: 'Flowgent Admin',
        applicationName: 'Security Autonomy Fixer',
        logo: '/auth/assets/themes/custom/flowgent.svg',
      },
    })
    const router = createMemoryRouter([
      {
        path: '/',
        element: <AppShell />,
        children: [
          { index: true, element: <div>console page</div> },
          { path: 'access-management/*', element: <AuthGuardAccessPage /> },
        ],
      },
    ])
    const user = userEvent.setup()
    render(<RouterProvider router={router} />)

    await user.click(screen.getByRole('button', { name: 'Account menu' }))
    expect(screen.getAllByText('Flowgent Admin')).not.toHaveLength(0)
    expect(screen.getAllByText('Security Autonomy Fixer')).not.toHaveLength(0)
    expect(screen.getAllByTestId('account-brand-logo')[0]).toHaveAttribute(
      'src',
      '/auth/assets/themes/custom/flowgent.svg',
    )

    await user.click(await screen.findByRole('menuitem', { name: 'Access Management' }))
    expect(await screen.findByRole('region', { name: 'Access Management' })).toBeVisible()
    expect(screen.queryByRole('navigation', { name: 'Primary navigation' })).not.toBeInTheDocument()
    expect(screen.getByTestId('account-menu-trigger')).toBeVisible()
    expect(router.state.location.pathname).toBe('/access-management')
    await user.click(screen.getByRole('button', { name: 'Back to workspace' }))
    expect(await screen.findByText('console page')).toBeVisible()
    expect(router.state.location.pathname).toBe('/')
  })
})
