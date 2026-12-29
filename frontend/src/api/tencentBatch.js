import { http } from '@/utils/request'

export const tencentBatchApi = {
  getConfig() {
    return http.get('/api/tencent-batch/config')
  },
  saveXhsKeywords(payload) {
    return http.put('/api/tencent-batch/xhs-keywords', payload)
  },
  updateExcludedAccounts(payload) {
    return http.put('/api/tencent-batch/excluded-accounts', payload)
  },
  loadSheet(sheetUrl) {
    return http.post('/api/tencent-batch/sheet/load', { sheet_url: sheetUrl })
  },
  preview(payload) {
    return http.post('/api/tencent-batch/preview', payload)
  },
  startRun(payload) {
    return http.post('/api/tencent-batch/runs', payload)
  },
  listRuns() {
    return http.get('/api/tencent-batch/runs')
  },
  getRunDetail(runId) {
    return http.get(`/api/tencent-batch/runs/${runId}`)
  },
  cancelRun(runId) {
    return http.post(`/api/tencent-batch/runs/${runId}/cancel`)
  },
  retryRun(runId) {
    return http.post(`/api/tencent-batch/runs/${runId}/retry`)
  },
  retryTask(runId, taskId) {
    return http.post(`/api/tencent-batch/runs/${runId}/tasks/${taskId}/retry`)
  },
  listFailedTasks(date) {
    return http.get('/api/tencent-batch/failed-tasks', { date })
  },
  retryFailedTasksByDate(date) {
    return http.post('/api/tencent-batch/failed-tasks/retry', { date })
  },
  checkAuth(sheetUrl) {
    return http.get('/api/tencent-batch/auth/status', { sheet_url: sheetUrl })
  },
  openLogin(sheetUrl) {
    return http.post('/api/tencent-batch/auth/login', { sheet_url: sheetUrl })
  },
  writeback(payload) {
    return http.post('/api/tencent-batch/writeback', payload)
  },
  setWritebackMaster(enabled) {
    return http.put('/api/tencent-batch/writeback/master', { enabled: Boolean(enabled) })
  },
  getAutopilotStatus() {
    return http.get('/api/tencent-batch/autopilot/status')
  },
  saveAutopilotConfig(payload) {
    return http.put('/api/tencent-batch/autopilot/config', payload)
  },
  startAutopilot(payload) {
    return http.post('/api/tencent-batch/autopilot/start', payload)
  },
  stopAutopilot(payload = {}) {
    return http.post('/api/tencent-batch/autopilot/stop', payload)
  },
  triggerAutopilotNow() {
    return http.post('/api/tencent-batch/autopilot/trigger-now')
  },
  regenerateAutopilotSchedule() {
    return http.post('/api/tencent-batch/autopilot/regenerate')
  }
}
