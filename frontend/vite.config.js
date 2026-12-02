import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '')
  const proxyTarget =
    env.VITE_LOCAL_API === 'true'
      ? 'http://localhost:3002'
      : env.VITE_API_URL || 'https://rift-ci-cd-backend.onrender.com'

  return {
    plugins: [react()],
    base: '/',
    server: {
      port: 5173,
      proxy: {
        '/api': {
          target: proxyTarget,
          changeOrigin: true,
        },
      },
    },
    build: {
      outDir: 'dist',
      assetsDir: 'assets',
      sourcemap: false,
    },
  }
})
