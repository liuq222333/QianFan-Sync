import { http } from '@/utils/request'

// 账号管理相关API
export const accountApi = {
  // 获取有效账号列表（带验证）
  getValidAccounts() {
    return http.get('/getValidAccounts')
  },

  // 获取账号列表（不带验证，快速加载）
  getAccounts() {
    return http.get('/getAccounts')
  },

  // 添加账号
  addAccount(data) {
    return http.post('/account', data)
  },

  // 更新账号
  updateAccount(data) {
    return http.post('/updateUserinfo', data)
  },

  // 删除账号
  deleteAccount(id) {
    return http.get(`/deleteAccount?id=${id}`)
  },

  // 同步账号资料（头像+昵称）
  syncProfile(id) {
    return http.post('/syncProfile', { id })
  },

  // ── 标签管理 ──
  getTags() {
    return http.get('/api/tags')
  },

  createTag(data) {
    return http.post('/api/tags', data)
  },

  deleteTag(id) {
    return http.delete(`/api/tags/${id}`)
  },

  setAccountTags(accountId, tagIds) {
    return http.put(`/api/accounts/${accountId}/tags`, { tag_ids: tagIds })
  },

  setBatchAccountTags(accountIds, tagIds) {
    return http.put('/api/accounts/batch/tags', {
      account_ids: accountIds,
      tag_ids: tagIds
    })
  },

  getAccountTags(accountId) {
    return http.get(`/api/accounts/${accountId}/tags`)
  },

  // ── cookie 字符串导入账号 ──

  // 列出所有支持 cookie 导入的平台
  getImportSupportedPlatforms() {
    return http.get('/platforms/import-supported')
  },

  // 启动一个 cookie 导入任务，返回 task_id
  startImportAccount(data) {
    return http.post('/importAccount', data)
  },

  // ── 账号拥有者（人员）与归属绑定 ──
  getOwners() {
    return http.get('/api/owners')
  },

  createOwner(data) {
    return http.post('/api/owners', data)
  },

  updateOwner(ownerId, data) {
    return http.put(`/api/owners/${ownerId}`, data)
  },

  deleteOwner(ownerId) {
    return http.delete(`/api/owners/${ownerId}`)
  },

  transferOwner(ownerId, targetWorkspace) {
    return http.post(`/api/owners/${ownerId}/transfer`, {
      target_workspace: targetWorkspace
    })
  },

  getWorkspaceCurrent() {
    return http.get('/api/workspace/current')
  },

  bindAccountsToOwner(ownerId, accountIds, mode = 'add') {
    return http.put(`/api/owners/${ownerId}/accounts`, {
      account_ids: accountIds,
      mode
    })
  },

  setAccountOwner(accountId, ownerId) {
    return http.put(`/api/accounts/${accountId}/owner`, {
      owner_id: ownerId
    })
  },

  setBatchAccountsOwner(accountIds, ownerId) {
    return http.put('/api/accounts/batch/owner', {
      account_ids: accountIds,
      owner_id: ownerId
    })
  }
}