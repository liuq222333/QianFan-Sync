<template>
  <div class="pc-page">
    <!-- 顶部操作栏 -->
    <header class="pc-header">
      <div class="pc-title-box">
        <h1>平台配置</h1>
        <p>
          按平台单独配置文案审查关键词、字数检测与专属 AI 改写提示词；仅发送到已启用的平台时才触发改写，改写内容只发送对应平台，不影响其他平台原文。
        </p>
      </div>
      <div class="pc-header-actions">
        <el-tag :type="llmConfig.has_api_key ? 'success' : 'warning'" effect="light" size="large">
          大模型：{{ llmConfig.has_api_key ? llmConfig.model : '未配置 API Key' }}
        </el-tag>
        <el-button @click="openLlmDialog">大模型接入配置</el-button>
        <el-badge :value="historyTotal" :hidden="historyTotal === 0" :max="999">
          <el-button type="primary" plain @click="openHistoryDrawer">
            改写历史
          </el-button>
        </el-badge>
      </div>
    </header>

    <!-- 主体：左侧平台列表 + 右侧独立配置表单 -->
    <div class="pc-layout" v-loading="loading">
      <!-- 左侧平台选择 -->
      <aside class="pc-sidebar">
        <div class="pc-sidebar-head">
          <span>选择平台（{{ enabledCount }}/{{ platformList.length }} 已启用）</span>
        </div>
        <div class="pc-platform-list">
          <button
            v-for="p in platformList"
            :key="p.platform"
            type="button"
            class="pc-plat-btn"
            :class="{ active: activePlatformKey === p.platform }"
            @click="selectPlatform(p.platform)"
          >
            <img v-if="platformLogos[p.platform]" :src="platformLogos[p.platform]" alt="" class="pc-plat-logo" />
            <div class="pc-plat-meta">
              <div class="pc-plat-name-row">
                <strong>{{ p.platform_name }}</strong>
                <span class="pc-status-dot" :class="{ on: p.enabled }" :title="p.enabled ? '已启用' : '未启用'" />
              </div>
              <span class="pc-plat-sub">
                {{ p.enabled ? `已启用 · ${(p.keywords || []).length}词` : '未启用（按原文发送）' }}
              </span>
            </div>
          </button>
        </div>
      </aside>

      <!-- 右侧当前平台配置 -->
      <main class="pc-main" v-if="form">
        <section class="pc-card">
          <div class="pc-card-head">
            <div class="pc-cur-plat">
              <img
                v-if="platformLogos[form.platform]"
                :src="platformLogos[form.platform]"
                alt=""
                class="pc-cur-logo"
              />
              <div>
                <h2>
                  {{ form.platform_name }}
                  <el-tag size="small" effect="plain" style="margin-left: 6px">
                    {{ form.mode === 'image' ? '图集平台' : '文章平台' }}
                  </el-tag>
                </h2>
                <p>以下规则仅在发送到「{{ form.platform_name }}」时生效，改写结果与其他平台完全隔离。</p>
              </div>
            </div>
            <div class="pc-enable-box">
              <el-switch
                v-model="form.enabled"
                size="large"
                active-text="启用审查与 AI 改写"
                inactive-text="关闭（原样发送）"
              />
            </div>
          </div>

          <el-alert
            v-if="form.enabled && !llmConfig.has_api_key"
            type="warning"
            show-icon
            :closable="false"
            title="当前尚未配置大模型 API Key，请先点击右上角「大模型接入配置」完成填写并测试连通。"
            style="margin-bottom: 16px"
          />

          <el-form label-width="120px" class="pc-form">
            <!-- 1. 违禁词 / 关键词检测 -->
            <el-form-item label="检测关键词">
              <div class="pc-kw-block">
                <div class="pc-kw-input-row">
                  <el-input
                    v-model="keywordInput"
                    placeholder="输入违禁词后回车添加（支持逗号或空格一次批量添加，如：刷单, 跟风搬运, 抄袭拼接, 混剪）"
                    clearable
                    @keyup.enter="addKeywordsFromInput"
                  />
                  <el-button @click="addKeywordsFromInput">添加</el-button>
                  <el-button link type="primary" @click="resetDefaultKeywords">恢复默认词库</el-button>
                  <el-button link type="danger" @click="form.keywords = []">清空</el-button>
                </div>
                <div class="pc-kw-tags" v-if="form.keywords.length">
                  <el-tag
                    v-for="kw in form.keywords"
                    :key="kw"
                    closable
                    type="danger"
                    effect="light"
                    @close="removeKeyword(kw)"
                  >
                    {{ kw }}
                  </el-tag>
                </div>
                <div v-else class="pc-muted">暂未配置违禁词（仅按字数检测触发改写）</div>
                <el-checkbox v-model="form.check_topics" style="margin-top: 6px">
                  同步检测「发布的话题文案」中的违禁词（避免 #混剪 / #搬运 残留在标签里）
                </el-checkbox>
              </div>
            </el-form-item>

            <!-- 2. 字数检测 -->
            <el-form-item label="标题字数检测">
              <div class="pc-len-row">
                <el-switch v-model="form.check_title_length" />
                <template v-if="form.check_title_length">
                  <span class="pc-len-label">最少</span>
                  <el-input-number v-model="form.min_title_len" :min="0" :max="200" size="small" />
                  <span class="pc-len-label">字，最多</span>
                  <el-input-number v-model="form.max_title_len" :min="1" :max="300" size="small" />
                  <span class="pc-len-label">字</span>
                  <span class="pc-muted">（平台默认 {{ form.default_min_title }} ~ {{ form.default_max_title }} 字）</span>
                </template>
                <span v-else class="pc-muted">不检测标题字数</span>
              </div>
            </el-form-item>

            <el-form-item label="正文字数检测">
              <div class="pc-len-row">
                <el-switch v-model="form.check_content_length" />
                <template v-if="form.check_content_length">
                  <span class="pc-len-label">最多</span>
                  <el-input-number v-model="form.max_content_len" :min="20" :max="20000" :step="50" size="small" />
                  <span class="pc-len-label">字</span>
                  <span class="pc-muted">（超出时自动交由大模型精简改写）</span>
                </template>
                <span v-else class="pc-muted">不检测正文字数</span>
              </div>
            </el-form-item>

            <!-- 3. 平台专属 AI 提示词 -->
            <el-form-item label="平台 AI 提示词">
              <div class="pc-prompt-block">
                <div class="pc-prompt-bar">
                  <span class="pc-muted">
                    系统会自动附加当前平台的违禁词清单、字数上下限及 JSON 输出约束，这里可重点描述「{{ form.platform_name }}」的语气、风格与合规要求。
                  </span>
                  <el-button link type="primary" size="small" @click="restoreDefaultPrompt">恢复默认提示词</el-button>
                </div>
                <el-input
                  v-model="form.prompt"
                  type="textarea"
                  :rows="6"
                  placeholder="请输入该平台专属的 AI 改写提示词"
                />
              </div>
            </el-form-item>

            <!-- 4. 改写失败兜底策略 -->
            <el-form-item label="异常兜底策略">
              <el-radio-group v-model="form.on_failure">
                <el-radio value="block">拦截中止该平台发布（推荐，防止带违禁词硬发导致限流/封号）</el-radio>
                <el-radio value="fallback">降级使用原文继续发送</el-radio>
              </el-radio-group>
            </el-form-item>
          </el-form>

          <div class="pc-footer-bar">
            <span class="pc-muted" v-if="form.updated_at">
              上次保存：{{ formatTime(form.updated_at) }}
            </span>
            <span v-else class="pc-muted">当前为默认规则，尚未单独保存</span>
            <div class="pc-footer-btns">
              <el-button @click="openTestDialog">在线试改写测试</el-button>
              <el-button type="primary" :loading="savingPlatform" @click="handleSavePlatform">
                保存「{{ form.platform_name }}」配置
              </el-button>
            </div>
          </div>
        </section>
      </main>
    </div>

    <!-- ========== 大模型接入配置弹窗 ========== -->
    <el-dialog v-model="llmDialogVisible" title="大模型接入配置（OpenAI 兼容接口）" width="560px">
      <el-form label-width="120px" size="default">
        <el-form-item label="API Base URL">
          <el-input
            v-model="llmForm.api_base_url"
            placeholder="如 https://api.deepseek.com/v1 或 https://dashscope.aliyuncs.com/compatible-mode/v1"
          />
        </el-form-item>
        <el-form-item label="API Key">
          <el-input
            v-model="llmForm.api_key"
            type="password"
            show-password
            :placeholder="llmConfig.has_api_key ? `已保存（${llmConfig.api_key_masked}），留空表示不修改` : '请输入 API Key'"
          />
        </el-form-item>
        <el-form-item label="模型名称">
          <el-input v-model="llmForm.model" placeholder="如 deepseek-chat / qwen-plus / doubao-1-5-pro-32k" />
        </el-form-item>
        <el-form-item label="温度 (Temperature)">
          <el-slider v-model="llmForm.temperature" :min="0" :max="1" :step="0.1" show-input style="width: 100%" />
        </el-form-item>
        <el-form-item label="超时 / 重试">
          <div class="pc-len-row">
            <span class="pc-len-label">超时</span>
            <el-input-number v-model="llmForm.timeout_seconds" :min="10" :max="180" size="small" />
            <span class="pc-len-label">秒，合规复检最多重试</span>
            <el-input-number v-model="llmForm.max_retries" :min="0" :max="5" size="small" />
            <span class="pc-len-label">次</span>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button :loading="testingLlm" @click="handleTestLlm">测试连通</el-button>
        <el-button @click="llmDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="savingLlm" @click="handleSaveLlm">保存配置</el-button>
      </template>
    </el-dialog>

    <!-- ========== 在线试改写弹窗 ========== -->
    <el-dialog
      v-model="testDialogVisible"
      :title="`在线试改写测试 · ${form?.platform_name || ''}`"
      width="820px"
    >
      <p class="pc-muted" style="margin: 0 0 12px">
        使用当前表单里的关键词、字数与提示词规则即时试跑（无需先保存），测试结果也会写入「改写历史」便于对比。
      </p>
      <el-form label-width="85px" size="small">
        <el-form-item label="测试标题">
          <el-input v-model="testInput.title" placeholder="输入带违禁词或超字数的标题" />
        </el-form-item>
        <el-form-item label="测试正文">
          <el-input v-model="testInput.content" type="textarea" :rows="4" placeholder="输入包含刷单、搬运、混剪等词或超长正文" />
        </el-form-item>
        <el-form-item label="测试话题">
          <el-input v-model="testInput.topics_raw" placeholder="例如 #短视频代拍 #混剪 #搬运" />
        </el-form-item>
      </el-form>

      <div v-if="testResult" class="pc-diff-card">
        <div class="pc-diff-head">
          <el-tag :type="testResult.rewritten ? 'success' : 'info'" size="small">
            {{ testResult.rewritten ? '已触发 AI 改写' : '内容合规，无需改写' }}
          </el-tag>
          <span v-if="testResult.triggers?.length" class="pc-muted">
            触发原因：{{ testResult.triggers.join('；') }}
          </span>
        </div>
        <div class="pc-diff-grid">
          <div class="pc-diff-col">
            <h4>改写前（原文）</h4>
            <div class="pc-diff-field">
              <label>标题（{{ testInput.title.length }}字）</label>
              <div>{{ testInput.title }}</div>
            </div>
            <div class="pc-diff-field">
              <label>正文（{{ testInput.content.length }}字）</label>
              <div class="pc-pre">{{ testInput.content }}</div>
            </div>
            <div class="pc-diff-field" v-if="testInput.topics_raw">
              <label>话题</label>
              <div>{{ testInput.topics_raw }}</div>
            </div>
          </div>
          <div class="pc-diff-col after">
            <h4>改写后（仅发 {{ form?.platform_name }}）</h4>
            <div class="pc-diff-field">
              <label>标题（{{ (testResult.title || '').length }}字）</label>
              <div>{{ testResult.title }}</div>
            </div>
            <div class="pc-diff-field">
              <label>正文（{{ (testResult.content || '').length }}字）</label>
              <div class="pc-pre">{{ testResult.content }}</div>
            </div>
            <div class="pc-diff-field" v-if="testResult.topics_raw">
              <label>话题</label>
              <div>{{ testResult.topics_raw }}</div>
            </div>
          </div>
        </div>
      </div>

      <template #footer>
        <el-button @click="testDialogVisible = false">关闭</el-button>
        <el-button type="primary" :loading="testingRewrite" @click="runTestRewrite">执行审查与试改写</el-button>
      </template>
    </el-dialog>

    <!-- ========== 改写历史追溯抽屉 ========== -->
    <el-drawer v-model="historyDrawerVisible" title="AI 改写历史追溯" size="78%">
      <div class="pc-hist-toolbar">
        <el-select v-model="histFilter.platform" placeholder="全部平台" clearable size="small" style="width: 130px" @change="loadHistory(1)">
          <el-option v-for="p in platformList" :key="p.platform" :label="p.platform_name" :value="p.platform" />
        </el-select>
        <el-select v-model="histFilter.status" placeholder="全部状态" clearable size="small" style="width: 120px" @change="loadHistory(1)">
          <el-option label="改写成功" value="success" />
          <el-option label="命中缓存" value="cache_hit" />
          <el-option label="改写失败" value="failed" />
        </el-select>
        <el-input
          v-model="histFilter.keyword"
          placeholder="搜索编号 / 标题 / 触发词 / 账号"
          clearable
          size="small"
          style="width: 240px"
          @keyup.enter="loadHistory(1)"
          @clear="loadHistory(1)"
        />
        <el-button size="small" type="primary" plain @click="loadHistory(1)">查询</el-button>
        <el-button size="small" @click="loadHistory(histPage)">刷新</el-button>
      </div>

      <el-table :data="historyItems" v-loading="historyLoading" border size="small" max-height="calc(100vh - 200px)">
        <el-table-column type="expand">
          <template #default="{ row }">
            <div class="pc-expand-diff">
              <div class="pc-diff-grid">
                <div class="pc-diff-col">
                  <h4>改写前（原文）</h4>
                  <div class="pc-diff-field">
                    <label>标题（{{ (row.original_title || '').length }}字）</label>
                    <div>{{ row.original_title }}</div>
                  </div>
                  <div class="pc-diff-field">
                    <label>正文（{{ (row.original_content || '').length }}字）</label>
                    <div class="pc-pre">{{ row.original_content }}</div>
                  </div>
                  <div class="pc-diff-field" v-if="row.original_topics">
                    <label>话题</label>
                    <div>{{ row.original_topics }}</div>
                  </div>
                </div>
                <div class="pc-diff-col after">
                  <h4>改写后（发送至 {{ row.platform_name }}）</h4>
                  <template v-if="row.status !== 'failed'">
                    <div class="pc-diff-field">
                      <label>标题（{{ (row.rewritten_title || '').length }}字）</label>
                      <div>{{ row.rewritten_title }}</div>
                    </div>
                    <div class="pc-diff-field">
                      <label>正文（{{ (row.rewritten_content || '').length }}字）</label>
                      <div class="pc-pre">{{ row.rewritten_content }}</div>
                    </div>
                    <div class="pc-diff-field" v-if="row.rewritten_topics">
                      <label>话题</label>
                      <div>{{ row.rewritten_topics }}</div>
                    </div>
                  </template>
                  <div v-else class="pc-err-box">
                    失败原因：{{ row.error_message || '未知错误' }}
                  </div>
                </div>
              </div>
              <div class="pc-expand-meta">
                <span>模型：{{ row.model || '-' }}</span>
                <span>调用次数：{{ row.attempts }}</span>
                <span>来源：{{ row.source === 'manual_test' ? '在线试改写' : '批量发布' }}</span>
                <span v-if="row.run_id">批次ID：{{ row.run_id }}</span>
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="时间" width="155">
          <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="编号" prop="row_code" width="90" />
        <el-table-column label="平台" prop="platform_name" width="85" />
        <el-table-column label="账号 / 来源" width="130" show-overflow-tooltip>
          <template #default="{ row }">
            {{ row.account_name || (row.source === 'manual_test' ? '在线试改写' : '-') }}
          </template>
        </el-table-column>
        <el-table-column label="触发原因" min-width="180">
          <template #default="{ row }">
            <div class="pc-trigger-tags">
              <el-tag v-for="(tr, i) in row.triggers || []" :key="i" size="small" type="warning" effect="plain">
                {{ tr }}
              </el-tag>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="标题变化" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">
            <span v-if="row.rewritten_title && row.rewritten_title !== row.original_title">
              {{ row.original_title }} → <strong>{{ row.rewritten_title }}</strong>
            </span>
            <span v-else>{{ row.original_title }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag size="small" :type="histStatusTag(row.status)">{{ histStatusLabel(row.status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="70">
          <template #default="{ row }">
            <el-button link type="danger" size="small" @click="handleDeleteHistory(row.id)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="pc-hist-pager">
        <el-pagination
          v-model:current-page="histPage"
          :page-size="20"
          :total="histTotalFiltered"
          layout="total, prev, pager, next"
          @current-change="loadHistory"
        />
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { platformConfigApi } from '@/api/platformConfig'

import douyinLogo from '@/assets/logos/douyin.png'
import xiaohongshuLogo from '@/assets/logos/xiaohongshu.png'
import zhihuLogo from '@/assets/logos/zhihu.png'
import baijiahaoLogo from '@/assets/logos/baijiahao.png'
import kuaishouLogo from '@/assets/logos/kuaishou.png'
import toutiaoLogo from '@/assets/logos/toutiao.png'
import dayuLogo from '@/assets/logos/dayu.png'
import csdnLogo from '@/assets/logos/csdn.png'
import weixinGzhLogo from '@/assets/logos/weixin_gzh.png'
import weiboLogo from '@/assets/logos/weibo.png'
import alipayLogo from '@/assets/logos/alipay.png'
import bilibiliLogo from '@/assets/logos/bilibili.png'
import sohuLogo from '@/assets/logos/sohu.png'

const platformLogos = {
  douyin: douyinLogo,
  xiaohongshu: xiaohongshuLogo,
  zhihu: zhihuLogo,
  baijiahao: baijiahaoLogo,
  kuaishou: kuaishouLogo,
  toutiao: toutiaoLogo,
  dayu: dayuLogo,
  csdn: csdnLogo,
  weixin_gzh: weixinGzhLogo,
  weibo: weiboLogo,
  alipay: alipayLogo,
  bilibili: bilibiliLogo,
  sohu: sohuLogo
}

const loading = ref(false)
const savingPlatform = ref(false)
const defaultKeywords = ref(['刷单', '跟风搬运', '搬运', '抄袭拼接', '抄袭', '混剪'])
const platformList = ref([])
const activePlatformKey = ref('douyin')
const form = ref(null)
const keywordInput = ref('')

// 全局 LLM 配置
const llmConfig = ref({
  api_base_url: 'https://api.deepseek.com/v1',
  model: 'deepseek-chat',
  temperature: 0.4,
  timeout_seconds: 45,
  max_retries: 2,
  has_api_key: false,
  api_key_masked: ''
})
const llmDialogVisible = ref(false)
const llmForm = ref({
  api_base_url: '',
  api_key: '',
  model: '',
  temperature: 0.4,
  timeout_seconds: 45,
  max_retries: 2
})
const savingLlm = ref(false)
const testingLlm = ref(false)

// 在线试改写
const testDialogVisible = ref(false)
const testingRewrite = ref(false)
const testResult = ref(null)
const testInput = ref({
  title: '告别跟风搬运和混剪，教你打造高转化原创内容实战方法总结',
  content: '很多新手做内容喜欢刷单、跟风搬运或者抄袭拼接混剪，这样非常容易被平台限流。建议做好原创内容策划，提升画面质感与真实体验。',
  topics_raw: '#电商运营 #混剪 #搬运 #内容创作'
})

// 改写历史抽屉
const historyDrawerVisible = ref(false)
const historyLoading = ref(false)
const historyTotal = ref(0)
const histTotalFiltered = ref(0)
const historyItems = ref([])
const histPage = ref(1)
const histFilter = ref({
  platform: '',
  status: '',
  keyword: ''
})

const enabledCount = computed(() => platformList.value.filter((p) => p.enabled).length)

function cloneConfig(cfg) {
  return {
    ...cfg,
    keywords: [...(cfg.keywords || [])]
  }
}

function selectPlatform(key) {
  activePlatformKey.value = key
  const found = platformList.value.find((p) => p.platform === key)
  if (found) {
    form.value = cloneConfig(found)
    keywordInput.value = ''
  }
}

async function fetchAll() {
  loading.value = true
  try {
    const res = await platformConfigApi.getAll()
    const data = res.data || {}
    llmConfig.value = data.llm || llmConfig.value
    defaultKeywords.value = data.default_keywords || defaultKeywords.value
    platformList.value = data.platforms || []
    historyTotal.value = data.history_total || 0
    if (platformList.value.length) {
      const target = platformList.value.some((p) => p.platform === activePlatformKey.value)
        ? activePlatformKey.value
        : platformList.value[0].platform
      selectPlatform(target)
    }
  } finally {
    loading.value = false
  }
}

function addKeywordsFromInput() {
  if (!form.value || !keywordInput.value.trim()) return
  const parts = keywordInput.value
    .split(/[\n\r,，、;；\s]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  const existing = new Set((form.value.keywords || []).map((k) => k.toLowerCase()))
  let added = 0
  for (const p of parts) {
    if (!existing.has(p.toLowerCase())) {
      form.value.keywords.push(p)
      existing.add(p.toLowerCase())
      added++
    }
  }
  keywordInput.value = ''
  if (added === 0) {
    ElMessage.info('输入的关键词已存在')
  }
}

function removeKeyword(kw) {
  if (!form.value) return
  form.value.keywords = form.value.keywords.filter((k) => k !== kw)
}

function resetDefaultKeywords() {
  if (!form.value) return
  form.value.keywords = [...defaultKeywords.value]
}

async function restoreDefaultPrompt() {
  if (!form.value) return
  const res = await platformConfigApi.getDefaultPrompt(form.value.platform)
  if (res.data?.prompt) {
    form.value.prompt = res.data.prompt
    ElMessage.success('已恢复该平台默认提示词（记得点击保存）')
  }
}

async function handleSavePlatform() {
  if (!form.value) return
  savingPlatform.value = true
  try {
    const payload = {
      enabled: form.value.enabled,
      prompt: form.value.prompt,
      keywords: form.value.keywords,
      check_title_length: form.value.check_title_length,
      min_title_len: form.value.min_title_len,
      max_title_len: form.value.max_title_len,
      check_content_length: form.value.check_content_length,
      max_content_len: form.value.max_content_len,
      check_topics: form.value.check_topics,
      on_failure: form.value.on_failure
    }
    const res = await platformConfigApi.savePlatform(form.value.platform, payload)
    const saved = res.data
    const idx = platformList.value.findIndex((p) => p.platform === saved.platform)
    if (idx >= 0) {
      platformList.value[idx] = { ...platformList.value[idx], ...saved }
    }
    form.value = cloneConfig(saved)
    ElMessage.success(res.msg || '保存成功')
  } finally {
    savingPlatform.value = false
  }
}

function openLlmDialog() {
  llmForm.value = {
    api_base_url: llmConfig.value.api_base_url || 'https://api.deepseek.com/v1',
    api_key: '',
    model: llmConfig.value.model || 'deepseek-chat',
    temperature: llmConfig.value.temperature ?? 0.4,
    timeout_seconds: llmConfig.value.timeout_seconds ?? 45,
    max_retries: llmConfig.value.max_retries ?? 2
  }
  llmDialogVisible.value = true
}

async function handleTestLlm() {
  testingLlm.value = true
  try {
    const res = await platformConfigApi.testLlm(llmForm.value)
    ElMessage.success(res.msg || '大模型连通测试通过')
  } finally {
    testingLlm.value = false
  }
}

async function handleSaveLlm() {
  savingLlm.value = true
  try {
    const res = await platformConfigApi.saveLlm(llmForm.value)
    llmConfig.value = res.data || llmConfig.value
    llmDialogVisible.value = false
    ElMessage.success(res.msg || '大模型配置已保存')
  } finally {
    savingLlm.value = false
  }
}

function openTestDialog() {
  testResult.value = null
  testDialogVisible.value = true
}

async function runTestRewrite() {
  if (!form.value) return
  testingRewrite.value = true
  try {
    const res = await platformConfigApi.testRewrite(form.value.platform, {
      title: testInput.value.title,
      content: testInput.value.content,
      topics_raw: testInput.value.topics_raw,
      row_code: 'TEST',
      config: {
        prompt: form.value.prompt,
        keywords: form.value.keywords,
        check_title_length: form.value.check_title_length,
        min_title_len: form.value.min_title_len,
        max_title_len: form.value.max_title_len,
        check_content_length: form.value.check_content_length,
        max_content_len: form.value.max_content_len,
        check_topics: form.value.check_topics,
        on_failure: 'block'
      }
    })
    testResult.value = res.data
    ElMessage.success(res.msg || '试改写完成')
    if (res.data?.history_id) {
      historyTotal.value += 1
    }
  } finally {
    testingRewrite.value = false
  }
}

async function openHistoryDrawer() {
  historyDrawerVisible.value = true
  await loadHistory(1)
}

async function loadHistory(page = 1) {
  histPage.value = page
  historyLoading.value = true
  try {
    const res = await platformConfigApi.getHistory({
      platform: histFilter.value.platform,
      status: histFilter.value.status,
      keyword: histFilter.value.keyword,
      page,
      page_size: 20
    })
    const data = res.data || {}
    historyItems.value = data.items || []
    histTotalFiltered.value = data.total || 0
    if (!histFilter.value.platform && !histFilter.value.status && !histFilter.value.keyword) {
      historyTotal.value = data.total || 0
    }
  } finally {
    historyLoading.value = false
  }
}

async function handleDeleteHistory(id) {
  try {
    await ElMessageBox.confirm('确定删除这条改写历史记录？', '确认删除', {
      type: 'warning',
      confirmButtonText: '删除',
      cancelButtonText: '取消'
    })
  } catch {
    return
  }
  await platformConfigApi.deleteHistory(id)
  ElMessage.success('已删除')
  await loadHistory(histPage.value)
}

function formatTime(iso) {
  return iso ? String(iso).replace('T', ' ').slice(0, 19) : ''
}

function histStatusLabel(s) {
  return { success: '改写成功', cache_hit: '缓存复用', failed: '改写失败' }[s] || s
}

function histStatusTag(s) {
  return { success: 'success', cache_hit: 'info', failed: 'danger' }[s] || 'info'
}

onMounted(() => {
  fetchAll()
})
</script>

<style scoped>
.pc-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 4px 2px 24px;
}

.pc-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.pc-title-box h1 {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
}

.pc-title-box p {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.pc-header-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.pc-layout {
  display: grid;
  grid-template-columns: 240px 1fr;
  gap: 16px;
  align-items: start;
}

@media (max-width: 960px) {
  .pc-layout {
    grid-template-columns: 1fr;
  }
}

.pc-sidebar {
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 10px;
  padding: 12px;
}

.pc-sidebar-head {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
  margin-bottom: 10px;
  padding: 0 4px;
}

.pc-platform-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.pc-plat-btn {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  text-align: left;
  padding: 10px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  cursor: pointer;
  color: var(--el-text-color-primary);
  transition: all 0.15s ease;
}

.pc-plat-btn:hover {
  background: var(--el-fill-color-light);
}

.pc-plat-btn.active {
  background: var(--el-color-primary-light-9);
  border-color: var(--el-color-primary-light-5);
}

.pc-plat-logo {
  width: 26px;
  height: 26px;
  border-radius: 6px;
  object-fit: contain;
  flex-shrink: 0;
}

.pc-plat-meta {
  flex: 1;
  min-width: 0;
}

.pc-plat-name-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 14px;
}

.pc-plat-sub {
  display: block;
  margin-top: 2px;
  font-size: 11px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.pc-status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--el-border-color-darker);
}

.pc-status-dot.on {
  background: var(--el-color-success);
  box-shadow: 0 0 0 3px var(--el-color-success-light-8);
}

.pc-card {
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 10px;
  padding: 18px 20px;
}

.pc-card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 14px;
  margin-bottom: 16px;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.pc-cur-plat {
  display: flex;
  align-items: center;
  gap: 12px;
}

.pc-cur-logo {
  width: 38px;
  height: 38px;
  border-radius: 8px;
  object-fit: contain;
}

.pc-cur-plat h2 {
  margin: 0;
  font-size: 16px;
  display: flex;
  align-items: center;
}

.pc-cur-plat p {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.pc-kw-block,
.pc-prompt-block {
  width: 100%;
}

.pc-kw-input-row {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 10px;
}

.pc-kw-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.pc-len-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.pc-len-label {
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.pc-prompt-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}

.pc-muted {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.pc-footer-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding-top: 14px;
  border-top: 1px dashed var(--el-border-color);
}

.pc-footer-btns {
  display: flex;
  gap: 10px;
}

.pc-diff-card {
  margin-top: 14px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 12px;
  background: var(--el-fill-color-lighter);
}

.pc-diff-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
}

.pc-diff-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}

@media (max-width: 800px) {
  .pc-diff-grid {
    grid-template-columns: 1fr;
  }
}

.pc-diff-col {
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 12px;
}

.pc-diff-col.after {
  border-color: var(--el-color-success-light-5);
}

.pc-diff-col h4 {
  margin: 0 0 10px;
  font-size: 13px;
  font-weight: 600;
}

.pc-diff-field {
  margin-bottom: 10px;
  font-size: 13px;
}

.pc-diff-field label {
  display: block;
  font-size: 11px;
  color: var(--el-text-color-secondary);
  margin-bottom: 3px;
}

.pc-pre {
  white-space: pre-wrap;
  line-height: 1.55;
  word-break: break-word;
}

.pc-hist-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}

.pc-expand-diff {
  padding: 10px 14px;
  background: var(--el-fill-color-lighter);
}

.pc-expand-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  margin-top: 10px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.pc-trigger-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.pc-err-box {
  color: var(--el-color-danger);
  font-size: 13px;
  line-height: 1.5;
}

.pc-hist-pager {
  margin-top: 14px;
  display: flex;
  justify-content: flex-end;
}
</style>
