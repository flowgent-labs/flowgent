import react from '@vitejs/plugin-react'
import { federation } from '@module-federation/vite'
import { defineConfig } from 'vitest/config'

export default defineConfig(({ mode }) => ({
  plugins: [
    react(),
    ...(mode === 'test'
      ? []
      : [
          federation({
            name: 'flowgent_host',
            shareStrategy: 'loaded-first',
            remotes: {
              authguard: {
                type: 'module',
                name: 'authguard',
                entry: '/auth/assets/authguard-remoteEntry.js',
              },
            },
            shared: {
              react: { singleton: true },
              'react-dom': { singleton: true },
              'react/jsx-runtime': { singleton: true },
            },
            dts: false,
          }),
        ]),
  ],
  server: {
    port: 5173,
    proxy: {
      '^/api/': {
        target: process.env.FLOWGENT_API_URL ?? 'http://127.0.0.1:9999',
        changeOrigin: true,
      },
      '^/_/': {
        target: process.env.FLOWGENT_API_URL ?? 'http://127.0.0.1:9999',
        changeOrigin: true,
      },
    },
  },
  test: {
    alias: Object.fromEntries(
      ['AccessManagement', 'LanguageMenuItem', 'ThemeMenuItem', 'AccessManagementMenuItem'].map(
        (name) => [
          `authguard/${name}`,
          new URL('./src/test/authguard-remote.tsx', import.meta.url).pathname,
        ],
      ),
    ),
    environment: 'jsdom',
    setupFiles: './src/test/setup.ts',
    include: ['src/**/*.test.{ts,tsx}'],
    exclude: ['node_modules/**'],
    coverage: { provider: 'v8', reporter: ['text', 'html'] },
  },
}))
