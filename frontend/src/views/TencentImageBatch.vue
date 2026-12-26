<template>
  <div class="tb-page">
    <header class="tb-header">
      <div class="tb-title-box">
        <h1>批量图文发布</h1>
        <p>自动读取腾讯文档「改写后文案 / 封面标题 / 话题 / 配图」，按平台全选已登录账号批量分发，并支持回写账号与链接。</p>
      </div>
      <div class="tb-header-actions">
        <el-tag :type="authTagType" effect="light" size="large">
          腾讯回写：{{ authText }}
        </el-tag>
        <el-button size="small" :loading="authLoading" @click="handleCheckAuth">检测登录态</el-button>
        <el-button size="small" type="primary" plain @click="handleOpenLogin">登录腾讯文档</el-button>
        <el-radio-group v-model="activeTab" size="default">
          <el-radio-button value="plan">发布计划</el-radio-button>
          <el-radio-button value="runs" @click="loadRuns">运行记录</el-radio-button>
        </el-radio-group>
      </div>
    </header>

    <!-- ========== Tab 1: 发布计划 ========== -->
    <template v-if="activeTab === 'plan'">
      <!-- 1. 腾讯文档链接区 -->
      <section class="tb-card">
        <div class="tb-bar">
          <h2>1. 腾讯文档数据源</h2>
          <span v-if="sheetMeta" class="tb-meta">
            《{{ sheetMeta.title }}》· 工作表「{{ sheetMeta.tab_name }}」· 有效 {{ sheetRows.length }} 条（忽略空行 {{ skippedEmpty }} 条）
          </span>
        </div>
        <div class="tb-url-row">
          <el-input
            v-model="sheetUrl"
            placeholder="请输入公开可读的腾讯文档表格链接，例如 https://docs.qq.com/sheet/xxx?tab=yyy"
            clearable
            @keyup.enter="handleLoadSheet"
          />
          <el-button type="primary" :loading="loadingSheet" @click="handleLoadSheet">
            拉取表格内容
          </el-button>
        </div>
      </section>

      <!-- 2. 平台与账号自动联动 + 发布选项 -->
      <div class="tb-grid">
        <section class="tb-card">
          <div class="tb-bar">
            <h2>2. 选择发布平台与账号 <small>已选 {{ selectedAccountIds.length }} 个账号</small></h2>
            <div class="tb-bar-right">
              <el-button link type="primary" @click="refreshConfig">刷新账号</el-button>
              <router-link class="tb-link" to="/account-management">去登录账号</router-link>
            </div>
          </div>
          <p class="tb-hint">可先按人员筛选，勾选平台后将自动选中当前人员在该平台下所有「已登录有效」的账号（也可逐个微调）。</p>

          <!-- 按人员筛选联动栏 -->
          <div class="tb-owner-filter" v-if="owners.length || unboundCount > 0">
            <span class="tb-owner-filter-label">按人员筛选：</span>
            <el-select
              v-model="selectedOwnerFilter"
              size="small"
              style="width: 240px"
              @change="onOwnerFilterChange"
            >
              <el-option label="全部人员" value="all" />
              <el-option
                v-for="o in owners"
                :key="o.id"
                :label="`${o.name}（有效 ${o.valid_count} / 共 ${o.account_count}）`"
                :value="o.id"
              />
              <el-option
                v-if="unboundCount > 0"
                :label="`未绑定账号（${unboundCount}）`"
                value="unbound"
              />
            </el-select>
            <el-button
              v-if="selectedOwnerFilter !== 'all'"
              link
              type="primary"
              size="small"
              @click="selectAllForCurrentOwner"
            >
              一键全选此人有效账号
            </el-button>
          </div>

          <div class="tb-platform-list">
            <div
              v-for="plat in platforms"
              :key="plat.key"
              class="tb-platform-item"
              :class="{ active: selectedPlatforms.includes(plat.key) }"
            >
              <div class="tb-platform-head">
                <el-checkbox
                  :model-value="selectedPlatforms.includes(plat.key)"
                  @change="(checked) => togglePlatform(plat.key, checked)"
                >
                  <span class="tb-plat-name">
                    <img v-if="platformLogos[plat.key]" :src="platformLogos[plat.key]" alt="" class="tb-plat-logo" />
                    <strong>{{ plat.name }}</strong>
                    <el-tag size="small" effect="plain">{{ plat.mode === 'image' ? '图集' : '文章HTML' }}</el-tag>
                  </span>
                </el-checkbox>
                <span class="tb-acc-stat">
                  有效 {{ validAccountsOf(plat.key).length }} / 共 {{ accountsOf(plat.key).length }}
                </span>
              </div>

              <div v-if="accountsOf(plat.key).length" class="tb-acc-chips">
                <el-checkbox-group v-model="selectedAccountIds" @change="onAccountCheckChange(plat.key)">
                  <el-checkbox
                    v-for="acc in accountsOf(plat.key)"
                    :key="acc.id"
                    :value="acc.id"
                    :disabled="!acc.valid"
                    border
                    size="small"
                  >
                    {{ acc.name }}
                    <span
                      v-if="acc.owner_name && selectedOwnerFilter === 'all'"
                      class="tb-acc-owner"
                      :style="{ color: acc.owner_color || '#6366f1' }"
                    >[{{ acc.owner_name }}]</span>
                    <span v-if="!acc.valid" class="tb-expired">(失效)</span>
                  </el-checkbox>
                </el-checkbox-group>
              </div>
              <div v-else class="tb-no-acc">
                {{ selectedOwnerFilter === 'all' ? '暂无已添加账号' : '当前筛选人员在此平台暂无账号' }}
              </div>
            </div>
          </div>
        </section>

        <section class="tb-card">
          <div class="tb-bar">
            <h2>3. 发布策略与参数</h2>
          </div>

          <el-form label-width="115px" size="default" class="tb-form">
            <el-form-item label="账号分配策略">
              <el-radio-group v-model="strategy">
                <el-radio value="broadcast">策略 B：全量广播（所选平台全部选中账号都发）</el-radio>
                <el-radio value="round_robin">策略 A：同平台轮询均分（每条每平台 1 个账号）</el-radio>
              </el-radio-group>
            </el-form-item>

            <el-form-item label="文章配图排版">
              <el-radio-group v-model="htmlLayout">
                <el-radio value="interleave">正文段落穿插配图（知乎/百家号）</el-radio>
                <el-radio value="bottom">正文在前、配图放文末</el-radio>
              </el-radio-group>
            </el-form-item>

            <el-form-item label="运行模式">
              <el-switch
                v-model="dryRun"
                active-text="演练 / 存草稿（推荐先测）"
                inactive-text="正式发布"
              />
            </el-form-item>

            <el-form-item label="任务间隔(秒)">
              <el-input-number v-model="intervalSeconds" :min="0" :max="300" :step="1" />
              <span class="tb-inline-tip">串行执行，避免多浏览器并发风控</span>
            </el-form-item>

            <el-form-item label="防重与回写">
              <el-checkbox v-model="skipPublished">跳过本地已发布成功项</el-checkbox>
              <el-checkbox v-model="autoWriteback" :disabled="dryRun">
                正式发布后自动回写账号到腾讯文档
              </el-checkbox>
            </el-form-item>
          </el-form>

          <div class="tb-summary-box">
            <div class="tb-summary-nums">
              <div><strong>{{ selectedRows.length }}</strong><span>已选内容行</span></div>
              <div><strong>{{ selectedPlatforms.length }}</strong><span>已选平台</span></div>
              <div><strong>{{ selectedAccountIds.length }}</strong><span>已选账号</span></div>
              <div><strong>{{ estimatedTaskCount }}</strong><span>预计任务数</span></div>
            </div>
            <div class="tb-submit-row">
              <el-button :loading="previewLoading" :disabled="!canRun" @click="handlePreview">
                预览任务分配
              </el-button>
              <el-button
                type="primary"
                size="large"
                :loading="starting"
                :disabled="!canRun"
                @click="handleStartRun"
              >
                {{ dryRun ? '开始演练发布' : '开始正式批量发布' }}
              </el-button>
            </div>
          </div>
        </section>
      </div>

      <!-- 3. 表格内容勾选表 -->
      <section class="tb-card">
        <div class="tb-bar">
          <h2>4. 腾讯表格待发内容 <small>已选 {{ selectedRows.length }} / {{ sheetRows.length }} 条</small></h2>
          <div class="tb-bar-right" v-if="sheetRows.length">
            <el-button size="small" @click="selectFirstN(1)">仅选第 1 条测试</el-button>
            <el-button size="small" @click="selectFirstN(3)">仅选前 3 条</el-button>
            <el-button size="small" @click="selectAllRows">全选有效行</el-button>
            <el-button size="small" link @click="clearSelectedRows">清空勾选</el-button>
          </div>
        </div>

        <el-table
          v-if="sheetRows.length"
          ref="rowsTableRef"
          :data="sheetRows"
          row-key="code"
          max-height="460"
          border
          @selection-change="onRowsSelectionChange"
        >
          <el-table-column type="selection" width="48" />
          <el-table-column label="编号" prop="code" width="100" />
          <el-table-column label="封面标题" prop="title" min-width="180" show-overflow-tooltip />
          <el-table-column label="改写后文案" min-width="260">
            <template #default="{ row }">
              <div class="tb-content-preview">{{ row.content }}</div>
            </template>
          </el-table-column>
          <el-table-column label="话题文案" prop="topics_raw" min-width="170" show-overflow-tooltip />
          <el-table-column label="配图" width="150">
            <template #default="{ row }">
              <div class="tb-img-cell">
                <el-tag size="small" :type="row.image_count ? 'success' : 'danger'">
                  {{ row.image_count }} 张
                </el-tag>
                <div class="tb-thumbs">
                  <img
                    v-for="(img, i) in (row.images || []).slice(0, 3)"
                    :key="i"
                    :src="proxyImageUrl(img.url)"
                    alt=""
                  />
                </div>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="已发布状态" min-width="150">
            <template #default="{ row }">
              <div class="tb-status-tags">
                <el-tag
                  v-for="p in platforms"
                  :key="p.key"
                  size="small"
                  :type="hasPublished(row, p.key) ? 'success' : 'info'"
                  effect="plain"
                >
                  {{ p.name }}: {{ hasPublished(row, p.key) ? '已发' : '未发' }}
                </el-tag>
              </div>
            </template>
          </el-table-column>
        </el-table>
        <el-empty v-else description="请先点击上方「拉取表格内容」读取腾讯文档数据" />
      </section>

      <!-- 分配预览弹窗 -->
      <el-dialog v-model="previewVisible" title="待执行任务分配预览" width="760px">
        <div v-if="previewResult">
          <el-alert
            type="info"
            :closable="false"
            :title="`策略：${previewResult.strategy === 'broadcast' ? '策略 B 全量广播' : '策略 A 轮询均分'} ｜ 涉及 ${previewResult.row_count} 行 ｜ 共 ${previewResult.task_count} 条发布任务 ｜ 跳过 ${previewResult.skipped_count} 条`"
            style="margin-bottom: 12px"
          />
          <el-table :data="previewResult.items" max-height="400" size="small" border>
            <el-table-column label="编号" prop="row_code" width="95" />
            <el-table-column label="平台" prop="platform_name" width="85" />
            <el-table-column label="方式" width="75">
              <template #default="{ row }">
                <el-tag size="small" effect="plain">{{ row.publish_mode === 'image' ? '图集' : '文章' }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="发布账号" prop="account_name" width="140" show-overflow-tooltip />
            <el-table-column label="标题" prop="title" min-width="180" show-overflow-tooltip />
            <el-table-column label="配图" prop="image_count" width="65" />
          </el-table>
        </div>
        <template #footer>
          <el-button @click="previewVisible = false">关闭</el-button>
          <el-button type="primary" :loading="starting" @click="confirmAndStart">确认并开始执行</el-button>
        </template>
      </el-dialog>
    </template>

    <!-- ========== Tab 2: 运行记录 & 回写 ========== -->
    <template v-else>
      <section class="tb-card">
        <div class="tb-bar">
          <h2>历史批次</h2>
          <el-button size="small" @click="loadRuns">刷新</el-button>
        </div>
        <el-table
          :data="runs"
          highlight-current-row
          max-height="220"
          size="small"
          border
          @current-change="(r) => r && selectRun(r.id)"
        >
          <el-table-column label="创建时间" prop="created_at" width="170">
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="文档" prop="sheet_title" min-width="150" show-overflow-tooltip />
          <el-table-column label="策略 / 模式" width="150">
            <template #default="{ row }">
              {{ row.strategy === 'broadcast' ? '全量广播' : '轮询' }} ·
              <el-tag size="small" :type="row.dry_run ? 'warning' : 'success'">
                {{ row.dry_run ? '演练' : '正式' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="进度" width="170">
            <template #default="{ row }">
              成功 {{ row.success_count }} / 失败 {{ row.failed_count }} / 共 {{ row.total_tasks }}
            </template>
          </el-table-column>
          <el-table-column label="状态" width="95">
            <template #default="{ row }">
              <el-tag size="small" :type="runStatusTag(row.status)">{{ runStatusLabel(row.status) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="说明" prop="message" min-width="180" show-overflow-tooltip />
        </el-table>
      </section>

      <section v-if="currentRun" class="tb-card">
        <div class="tb-bar">
          <h2>
            批次任务详情
            <el-tag size="small" :type="runStatusTag(currentRun.status)" style="margin-left: 8px">
              {{ runStatusLabel(currentRun.status) }}
            </el-tag>
          </h2>
          <div class="tb-bar-right">
            <el-button
              v-if="['queued', 'running'].includes(currentRun.status)"
              size="small"
              type="danger"
              plain
              @click="handleCancelRun"
            >
              取消剩余任务
            </el-button>
            <el-button
              v-if="!['queued', 'running'].includes(currentRun.status) && currentRun.failed_count > 0"
              size="small"
              type="warning"
              @click="handleRetryRun"
            >
              重试失败任务
            </el-button>
            <el-button
              size="small"
              type="success"
              :loading="writebackLoading"
              @click="handleWriteback(true)"
            >
              同步链接并回写腾讯文档
            </el-button>
            <el-button size="small" @click="selectRun(currentRun.id)">刷新详情</el-button>
          </div>
        </div>

        <el-progress
          :percentage="runProgress"
          :status="currentRun.status === 'done' ? 'success' : (currentRun.status === 'failed' ? 'exception' : undefined)"
          style="margin-bottom: 14px"
        />

        <el-table :data="currentTasks" max-height="460" size="small" border>
          <el-table-column label="编号" prop="row_code" width="95" />
          <el-table-column label="平台" prop="platform_name" width="80" />
          <el-table-column label="账号" prop="account_name" width="130" show-overflow-tooltip />
          <el-table-column label="标题" prop="title" min-width="160" show-overflow-tooltip />
          <el-table-column label="发布状态" width="95">
            <template #default="{ row }">
              <el-tag size="small" :type="taskStatusTag(row.status)">{{ taskStatusLabel(row.status) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="发布链接" min-width="180" show-overflow-tooltip>
            <template #default="{ row }">
              <a v-if="row.publish_url" :href="row.publish_url" target="_blank" class="tb-link">{{ row.publish_url }}</a>
              <span v-else class="tb-muted">{{ row.status === 'success' ? '待异步同步抓链' : '-' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="腾讯回写" width="110">
            <template #default="{ row }">
              <el-tag size="small" :type="wbTag(row.writeback_status)">{{ wbLabel(row.writeback_status) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="错误信息" min-width="180" show-overflow-tooltip>
            <template #default="{ row }">
              <span class="tb-err">{{ row.error_message || row.writeback_error || '' }}</span>
            </template>
          </el-table-column>
        </el-table>
      </section>
    </template>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, nextTick } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { tencentBatchApi } from '@/api/tencentBatch'

import douyinLogo from '@/assets/logos/douyin.png'
import xiaohongshuLogo from '@/assets/logos/xiaohongshu.png'
import zhihuLogo from '@/assets/logos/zhihu.png'
import baijiahaoLogo from '@/assets/logos/baijiahao.png'

const platformLogos = {
  douyin: douyinLogo,
  xiaohongshu: xiaohongshuLogo,
  zhihu: zhihuLogo,
  baijiahao: baijiahaoLogo
}

const activeTab = ref('plan')
const sheetUrl = ref('')
const sheetMeta = ref(null)
const sheetRows = ref([])
const skippedEmpty = ref(0)
const selectedRows = ref([])
const rowsTableRef = ref(null)

const platforms = ref([])
const accountsByPlatform = ref({})
const owners = ref([])
const unboundCount = ref(0)
// 'all' | 'unbound' | number(ownerId)
const selectedOwnerFilter = ref('all')
const selectedPlatforms = ref([])
const selectedAccountIds = ref([])

// 默认策略 B（全量广播）、正文段落穿插配图、演练模式开启防误发
const strategy = ref('broadcast')
const htmlLayout = ref('interleave')
const dryRun = ref(true)
const intervalSeconds = ref(5)
const skipPublished = ref(false)
const autoWriteback = ref(true)

const loadingSheet = ref(false)
const previewLoading = ref(false)
const starting = ref(false)
const previewVisible = ref(false)
const previewResult = ref(null)

// 腾讯文档登录态与回写
const authLoading = ref(false)
const authState = ref({ logged_in: false, status: 'unknown', message: '未检测' })
const writebackLoading = ref(false)

// 运行记录
const runs = ref([])
const currentRun = ref(null)
const currentTasks = ref([])
let pollTimer = null

const authText = computed(() => {
  if (authState.value.logged_in) return '已登录'
  if (authState.value.status === 'logging_in') return '登录中...'
  if (authState.value.status === 'unknown') return '未检测'
  return '未登录 / 已过期'
})

const authTagType = computed(() => {
  if (authState.value.logged_in) return 'success'
  if (authState.value.status === 'unknown') return 'info'
  return 'warning'
})

function accountsOf(pkey) {
  const list = accountsByPlatform.value[pkey] || []
  if (selectedOwnerFilter.value === 'all') return list
  if (selectedOwnerFilter.value === 'unbound') {
    return list.filter((a) => a.owner_id == null)
  }
  return list.filter((a) => a.owner_id === selectedOwnerFilter.value)
}

function validAccountsOf(pkey) {
  return accountsOf(pkey).filter((a) => a.valid)
}

function onOwnerFilterChange() {
  // 切换人员后，基于已选平台自动重选该人员名下对应平台的有效账号
  const prevPlatforms = [...selectedPlatforms.value]
  selectedAccountIds.value = []
  const nextPlatforms = []
  const nextIds = new Set()

  const targetPlats = prevPlatforms.length ? prevPlatforms : platforms.value.map((p) => p.key)
  for (const pkey of targetPlats) {
    const validIds = validAccountsOf(pkey).map((a) => a.id)
    if (validIds.length > 0) {
      nextPlatforms.push(pkey)
      validIds.forEach((id) => nextIds.add(id))
    }
  }
  selectedPlatforms.value = nextPlatforms
  selectedAccountIds.value = Array.from(nextIds)
}

function selectAllForCurrentOwner() {
  const nextPlatforms = []
  const nextIds = new Set()
  for (const p of platforms.value) {
    const validIds = validAccountsOf(p.key).map((a) => a.id)
    if (validIds.length > 0) {
      nextPlatforms.push(p.key)
      validIds.forEach((id) => nextIds.add(id))
    }
  }
  selectedPlatforms.value = nextPlatforms
  selectedAccountIds.value = Array.from(nextIds)
}

function togglePlatform(pkey, checked) {
  const validIds = validAccountsOf(pkey).map((a) => a.id)
  const allIds = accountsOf(pkey).map((a) => a.id)
  if (checked) {
    if (!selectedPlatforms.value.includes(pkey)) {
      selectedPlatforms.value = [...selectedPlatforms.value, pkey]
    }
    // 自动选中该平台下所有已登录有效账号
    const next = new Set(selectedAccountIds.value)
    validIds.forEach((id) => next.add(id))
    selectedAccountIds.value = Array.from(next)
    if (!validIds.length) {
      ElMessage.warning(`当前「${platforms.value.find((p) => p.key === pkey)?.name || pkey}」暂无已登录有效账号`)
    }
  } else {
    selectedPlatforms.value = selectedPlatforms.value.filter((k) => k !== pkey)
    const removeSet = new Set(allIds)
    selectedAccountIds.value = selectedAccountIds.value.filter((id) => !removeSet.has(id))
  }
}

function onAccountCheckChange(pkey) {
  const platIds = new Set(accountsOf(pkey).map((a) => a.id))
  const hasAny = selectedAccountIds.value.some((id) => platIds.has(id))
  if (hasAny && !selectedPlatforms.value.includes(pkey)) {
    selectedPlatforms.value = [...selectedPlatforms.value, pkey]
  } else if (!hasAny && selectedPlatforms.value.includes(pkey)) {
    selectedPlatforms.value = selectedPlatforms.value.filter((k) => k !== pkey)
  }
}

const estimatedTaskCount = computed(() => {
  if (!selectedRows.value.length || !selectedPlatforms.value.length) return 0
  if (strategy.value === 'round_robin') {
    const activePlats = selectedPlatforms.value.filter((pkey) =>
      accountsOf(pkey).some((a) => selectedAccountIds.value.includes(a.id))
    )
    return selectedRows.value.length * activePlats.length
  }
  return selectedRows.value.length * selectedAccountIds.value.length
})

const canRun = computed(
  () =>
    !!sheetUrl.value.trim() &&
    selectedRows.value.length > 0 &&
    selectedPlatforms.value.length > 0 &&
    selectedAccountIds.value.length > 0
)

function hasPublished(row, pkey) {
  const sheetUrlVal = row.sheet_published?.[pkey]?.url
  const localArr = row.local_published?.[pkey] || []
  return Boolean(sheetUrlVal) || localArr.length > 0
}

function onRowsSelectionChange(val) {
  selectedRows.value = val || []
}

async function selectFirstN(n) {
  if (!rowsTableRef.value) return
  rowsTableRef.value.clearSelection()
  await nextTick()
  sheetRows.value.slice(0, n).forEach((row) => {
    rowsTableRef.value.toggleRowSelection(row, true)
  })
}

async function selectAllRows() {
  if (!rowsTableRef.value) return
  rowsTableRef.value.clearSelection()
  await nextTick()
  sheetRows.value.forEach((row) => {
    rowsTableRef.value.toggleRowSelection(row, true)
  })
}

function clearSelectedRows() {
  rowsTableRef.value?.clearSelection()
}

async function refreshConfig() {
  const res = await tencentBatchApi.getConfig()
  const data = res.data || {}
  if (!sheetUrl.value && data.sheet_url) {
    sheetUrl.value = data.sheet_url
  }
  platforms.value = data.platforms || []
  accountsByPlatform.value = data.accounts_by_platform || {}
  owners.value = data.owners || []
  unboundCount.value = data.unbound_count || 0

  // 若首次进入且尚未手动选平台，自动把有已登录账号的平台都勾上
  if (!selectedPlatforms.value.length) {
    for (const p of platforms.value) {
      if (validAccountsOf(p.key).length > 0) {
        togglePlatform(p.key, true)
      }
    }
  }
  if (data.active_run_id) {
    activeTab.value = 'runs'
    await loadRuns()
    await selectRun(data.active_run_id)
  }
}

async function handleLoadSheet() {
  if (!sheetUrl.value.trim()) {
    ElMessage.warning('请先输入腾讯文档链接')
    return
  }
  loadingSheet.value = true
  try {
    const res = await tencentBatchApi.loadSheet(sheetUrl.value.trim())
    const data = res.data || {}
    sheetMeta.value = data.sheet || null
    sheetRows.value = data.rows || []
    skippedEmpty.value = data.skipped_empty || 0
    await nextTick()
    // 默认勾选全部有效行，方便直接开测（也可点「仅选第 1 条测试」）
    selectAllRows()
    ElMessage.success(`成功读取 ${sheetRows.value.length} 条有效图文内容`)
  } finally {
    loadingSheet.value = false
  }
}

function buildPayload() {
  return {
    sheet_url: sheetUrl.value.trim(),
    sheet_title: sheetMeta.value?.title || '',
    rows: selectedRows.value,
    platforms: selectedPlatforms.value,
    account_ids: selectedAccountIds.value,
    strategy: strategy.value,
    html_layout: htmlLayout.value,
    dry_run: dryRun.value,
    auto_writeback: autoWriteback.value,
    interval_seconds: intervalSeconds.value,
    skip_published: skipPublished.value
  }
}

async function handlePreview() {
  previewLoading.value = true
  try {
    const res = await tencentBatchApi.preview(buildPayload())
    previewResult.value = res.data
    previewVisible.value = true
  } finally {
    previewLoading.value = false
  }
}

async function confirmAndStart() {
  previewVisible.value = false
  await handleStartRun()
}

async function handleStartRun() {
  if (!dryRun.value) {
    try {
      await ElMessageBox.confirm(
        `当前为「正式发布」模式，即将生成约 ${estimatedTaskCount.value} 条任务并真实发布到所选平台，确定继续？`,
        '确认正式批量发布',
        { type: 'warning', confirmButtonText: '确认发布', cancelButtonText: '取消' }
      )
    } catch {
      return
    }
  }
  starting.value = true
  try {
    const res = await tencentBatchApi.startRun(buildPayload())
    const runId = res.data?.run_id
    ElMessage.success(res.msg || '批量发布任务已启动')
    activeTab.value = 'runs'
    await loadRuns()
    if (runId) {
      await selectRun(runId)
    }
  } finally {
    starting.value = false
  }
}

async function handleCheckAuth() {
  authLoading.value = true
  try {
    const res = await tencentBatchApi.checkAuth(sheetUrl.value.trim())
    authState.value = res.data || { logged_in: false, status: 'expired', message: '未登录' }
    if (authState.value.logged_in) {
      ElMessage.success(authState.value.message || '腾讯文档登录有效')
    } else {
      ElMessage.warning(authState.value.message || '腾讯文档未登录')
    }
  } finally {
    authLoading.value = false
  }
}

async function handleOpenLogin() {
  const res = await tencentBatchApi.openLogin(sheetUrl.value.trim())
  authState.value = { logged_in: false, status: 'logging_in', message: '登录窗口已打开' }
  ElMessage.info(res.msg || '已弹出腾讯文档登录窗口，请登录后关闭窗口')
}

async function loadRuns() {
  const res = await tencentBatchApi.listRuns()
  runs.value = res.data || []
  if (!currentRun.value && runs.value.length) {
    await selectRun(runs.value[0].id)
  }
}

async function selectRun(runId) {
  const res = await tencentBatchApi.getRunDetail(runId)
  currentRun.value = res.data?.run || null
  currentTasks.value = res.data?.tasks || []
  schedulePolling()
}

function schedulePolling() {
  stopPolling()
  if (currentRun.value && ['queued', 'running'].includes(currentRun.value.status)) {
    pollTimer = setInterval(async () => {
      if (!currentRun.value) return stopPolling()
      try {
        const res = await tencentBatchApi.getRunDetail(currentRun.value.id)
        currentRun.value = res.data?.run || null
        currentTasks.value = res.data?.tasks || []
        const listRes = await tencentBatchApi.listRuns()
        runs.value = listRes.data || []
        if (!currentRun.value || !['queued', 'running'].includes(currentRun.value.status)) {
          stopPolling()
        }
      } catch {
        stopPolling()
      }
    }, 3000)
  }
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

const runProgress = computed(() => {
  if (!currentRun.value || !currentRun.value.total_tasks) return 0
  const done = (currentRun.value.success_count || 0) + (currentRun.value.failed_count || 0) + (currentRun.value.skipped_count || 0)
  return Math.min(100, Math.round((done / currentRun.value.total_tasks) * 100))
})

async function handleCancelRun() {
  if (!currentRun.value) return
  await tencentBatchApi.cancelRun(currentRun.value.id)
  ElMessage.info('已发送取消指令，当前任务结束后停止')
  await selectRun(currentRun.value.id)
}

async function handleRetryRun() {
  if (!currentRun.value) return
  const res = await tencentBatchApi.retryRun(currentRun.value.id)
  ElMessage.success(res.msg || '已重新入队')
  await selectRun(currentRun.value.id)
}

async function handleWriteback(includeAllSuccess = false) {
  if (!currentRun.value) return
  writebackLoading.value = true
  try {
    const res = await tencentBatchApi.writeback({
      run_id: currentRun.value.id,
      sheet_url: currentRun.value.sheet_url,
      trigger_sync: true,
      include_all_success: includeAllSuccess
    })
    ElMessage.success(res.msg || '回写完成')
    await selectRun(currentRun.value.id)
  } finally {
    writebackLoading.value = false
  }
}

function proxyImageUrl(url) {
  return `/api/tencent-batch/image-proxy?url=${encodeURIComponent(url || '')}`
}

function formatTime(iso) {
  return iso ? String(iso).replace('T', ' ').slice(0, 19) : ''
}

function runStatusLabel(s) {
  return { queued: '排队中', running: '执行中', done: '已完成', cancelled: '已取消', failed: '失败' }[s] || s
}

function runStatusTag(s) {
  return { queued: 'info', running: 'primary', done: 'success', cancelled: 'warning', failed: 'danger' }[s] || 'info'
}

function taskStatusLabel(s) {
  return { pending: '待执行', running: '发布中', success: '成功', failed: '失败', cancelled: '已取消', skipped: '跳过' }[s] || s
}

function taskStatusTag(s) {
  return { pending: 'info', running: 'primary', success: 'success', failed: 'danger', cancelled: 'warning', skipped: 'info' }[s] || 'info'
}

function wbLabel(s) {
  return { none: '无需回写', pending_account: '待回写', pending_url: '待回写链接', done: '已回写', failed: '回写失败' }[s] || s
}

function wbTag(s) {
  return { none: 'info', pending_account: 'warning', pending_url: 'warning', done: 'success', failed: 'danger' }[s] || 'info'
}

onMounted(async () => {
  await refreshConfig()
})

onUnmounted(() => {
  stopPolling()
})
</script>

<style scoped>
.tb-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 4px 2px 24px;
}

.tb-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.tb-title-box h1 {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
}

.tb-title-box p {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.tb-header-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.tb-card {
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 10px;
  padding: 16px;
}

.tb-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 12px;
}

.tb-bar h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
}

.tb-bar h2 small {
  font-weight: 400;
  color: var(--el-text-color-secondary);
  margin-left: 6px;
}

.tb-bar-right {
  display: flex;
  align-items: center;
  gap: 8px;
}

.tb-meta,
.tb-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin: 0 0 10px;
}

.tb-url-row {
  display: flex;
  gap: 10px;
}

.tb-grid {
  display: grid;
  grid-template-columns: 1.15fr 1fr;
  gap: 16px;
}

@media (max-width: 1100px) {
  .tb-grid {
    grid-template-columns: 1fr;
  }
}

.tb-platform-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.tb-platform-item {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 10px 12px;
  transition: border-color 0.2s;
}

.tb-platform-item.active {
  border-color: var(--el-color-primary-light-3);
  background: var(--el-color-primary-light-9);
}

.tb-platform-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.tb-plat-name {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.tb-plat-logo {
  width: 18px;
  height: 18px;
  border-radius: 4px;
  object-fit: contain;
}

.tb-acc-stat {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.tb-acc-chips :deep(.el-checkbox-group) {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tb-acc-chips :deep(.el-checkbox.is-bordered) {
  margin-right: 0;
  background: var(--el-bg-color);
}

.tb-expired {
  color: var(--el-color-danger);
  font-size: 11px;
}

.tb-owner-filter {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.tb-owner-filter-label {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.tb-acc-owner {
  font-size: 11px;
  margin-left: 4px;
  font-weight: 500;
}

.tb-no-acc {
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

.tb-form :deep(.el-form-item) {
  margin-bottom: 12px;
}

.tb-inline-tip {
  margin-left: 10px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.tb-summary-box {
  margin-top: 14px;
  padding-top: 14px;
  border-top: 1px dashed var(--el-border-color);
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.tb-summary-nums {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 8px;
  text-align: center;
}

.tb-summary-nums div {
  background: var(--el-fill-color-light);
  border-radius: 8px;
  padding: 8px 4px;
}

.tb-summary-nums strong {
  display: block;
  font-size: 18px;
  color: var(--el-color-primary);
}

.tb-summary-nums span {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.tb-submit-row {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
}

.tb-content-preview {
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
}

.tb-img-cell {
  display: flex;
  align-items: center;
  gap: 6px;
}

.tb-thumbs {
  display: flex;
  gap: 3px;
}

.tb-thumbs img {
  width: 28px;
  height: 28px;
  object-fit: cover;
  border-radius: 4px;
  border: 1px solid var(--el-border-color-lighter);
}

.tb-status-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.tb-link {
  color: var(--el-color-primary);
  text-decoration: none;
  font-size: 12px;
}

.tb-muted {
  color: var(--el-text-color-placeholder);
  font-size: 12px;
}

.tb-err {
  color: var(--el-color-danger);
  font-size: 12px;
}
</style>
