import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'

export default defineConfig({
  base: '/',
  plugins: [vue()],
  build: {
    outDir: resolve(__dirname, '../backend/app/static/v3'),
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:18097',
      '/emby': 'http://127.0.0.1:18097',
    },
  },
})
