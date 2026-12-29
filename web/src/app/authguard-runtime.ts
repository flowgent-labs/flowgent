import { createInstance } from '@module-federation/runtime'
import React from 'react'
import * as ReactDOM from 'react-dom'
import * as jsxRuntime from 'react/jsx-runtime'

function createAuthGuardRuntime() {
  const shared = (lib: () => unknown) => ({
    version: React.version,
    lib,
    shareConfig: { singleton: true, requiredVersion: React.version },
  })
  return createInstance({
    name: 'flowgent_host',
    shareStrategy: 'loaded-first',
    remotes: [
      { name: 'authguard', type: 'module', entry: '/auth/assets/authguard-remoteEntry.js' },
    ],
    shared: {
      react: shared(() => React),
      'react-dom': shared(() => ReactDOM),
      'react/jsx-runtime': shared(() => jsxRuntime),
    },
  })
}

let runtime: ReturnType<typeof createAuthGuardRuntime> | undefined

export async function loadAuthGuardModule<Module>(name: string): Promise<Module> {
  const remote = await (runtime ??= createAuthGuardRuntime()).loadRemote<Module>(
    `authguard/${name}`,
  )
  if (!remote) throw new Error(`AuthGuard remote module ${name} is unavailable`)
  return remote
}
