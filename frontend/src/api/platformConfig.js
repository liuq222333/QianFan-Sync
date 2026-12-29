import { http } from '@/utils/request'

export const platformConfigApi = {
  getAll() {
    return http.get('/api/platform-config')
  },
  saveLlm(payload) {
    return http.put('/api/platform-config/llm', payload)
  },
  testLlm(payload) {
    return http.post('/api/platform-config/llm/test', payload)
  },
  savePlatform(platformKey, payload) {
    return http.put(`/api/platform-config/platforms/${platformKey}`, payload)
  },
  getDefaultPrompt(platformKey) {
    return http.post(`/api/platform-config/platforms/${platformKey}/default-prompt`)
  },
  testRewrite(platformKey, payload) {
    return http.post(`/api/platform-config/platforms/${platformKey}/test-rewrite`, payload)
  },
  getHistory(params) {
    return http.get('/api/platform-config/history', params)
  },
  deleteHistory(id) {
    return http.delete(`/api/platform-config/history/${id}`)
  }
}
