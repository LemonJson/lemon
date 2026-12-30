import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    allowedHosts: [
      '.trycloudflare.com',
      '.serveo.net',
      '.serveousercontent.com',
      '.pinggy.link', '.pinggy.io',
      '.loca.lt',
    ],
    proxy: {
      // 本地开发后端使用 8001（8000 留给生产/已部署服务）
      '/api': 'http://127.0.0.1:8001'
    }
  }
})
