import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'

// Waitress 默认监听 IPv4，避免 localhost 优先解析到 ::1。
const backendUrl = `http://127.0.0.1:${process.env.SAU_PORT || 5409}`

// https://vite.dev/config/
export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
    },
  },
  css: {
    preprocessorOptions: {
      scss: {
        // 移除自动导入，改用@use语法
      }
    }
  },
  server: {
    port: 5173,
    open: true,
    proxy: {
      '/login': {
        target: backendUrl,
        changeOrigin: true,
        timeout: 120000,
        proxyTimeout: 120000,
      },
      '/upload': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/uploadSave': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/getFiles': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/getFile': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/deleteFile': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/getAccounts': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/getValidAccounts': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/deleteAccount': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/postVideo': {
        target: backendUrl,
        changeOrigin: true,
        timeout: 120000,
        proxyTimeout: 120000,
      },
      '/postVideoBatch': {
        target: backendUrl,
        changeOrigin: true,
        timeout: 120000,
        proxyTimeout: 120000,
      },
      '/updateUserinfo': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/uploadCookie': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/downloadCookie': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/syncProfile': {
        target: backendUrl,
        changeOrigin: true,
        timeout: 120000,
        proxyTimeout: 120000,
      },
      '/openCreatorCenter': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/checkAccount': {
        target: backendUrl,
        changeOrigin: true,
        timeout: 120000,
        proxyTimeout: 120000,
      },
      // cookie 字符串导入账号（BasePlatform.import_cookie）
      '/importAccount': {
        target: backendUrl,
        changeOrigin: true,
        timeout: 120000,
        proxyTimeout: 120000,
      },
      '/platforms': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/api': {
        target: backendUrl,
        changeOrigin: true,
      },
    }
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    chunkSizeWarningLimit: 1600,
    rollupOptions: {
      output: {
        manualChunks: {
          vue: ['vue', 'vue-router', 'pinia'],
          elementPlus: ['element-plus'],
          utils: ['axios']
        }
      }
    }
  }
})
