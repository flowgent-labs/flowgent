import type { authguard_remote_props } from 'authguard/AccessManagement'

export default function AuthGuardRemote(
  props: Partial<authguard_remote_props> & {
    authguard_on_access_management?: () => void
  },
) {
  if (props.authguard_on_return)
    return (
      <section aria-label="Access Management">
        <button onClick={props.authguard_on_return}>Back to workspace</button>
      </section>
    )
  if (props.authguard_on_access_management)
    return (
      <button role="menuitem" onClick={props.authguard_on_access_management}>
        Access Management
      </button>
    )
  return null
}
