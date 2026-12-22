<template>
  <div class="gh">
    <header>
      <img src="@/assets/logos/taobao_guanghe.png" alt="" />
      <div class="grow">
        <h1>淘宝光合</h1>
        <p>使用千帆账号，在光合批量发布页按账号分批提交。</p>
      </div>
      <el-radio-group v-model="tab" :disabled="outdated">
        <el-radio-button value="plan">发布计划</el-radio-button>
        <el-radio-button value="runs" @click="history()">运行记录</el-radio-button>
      </el-radio-group>
    </header>

    <el-alert v-if="outdated" type="warning" title="当前后端尚未加载光合批量发布接口"
      description="请重启千帆后端并刷新此页。当前页面不会提交任务。" :closable="false" show-icon />
    <template v-else-if="tab === 'plan'">
      <section>
        <div class="bar">
          <h2>视频与文案 <small>{{ rows.length }} 条</small></h2>
          <el-button text @click="download()">下载模板</el-button>
          <el-button @click="sheetInput.click()" :disabled="busy">导入表格</el-button>
          <el-button @click="folderInput.click()" :disabled="busy">文件夹入库</el-button>
          <el-button type="primary" @click="openPicker" :disabled="busy">从素材库选择</el-button>
          <input ref="sheetInput" type="file" hidden accept=".xlsx,.xlsm,.csv" @change="importSheet" />
          <input ref="folderInput" type="file" hidden webkitdirectory multiple @change="importFolder" />
        </div>
        <p>表格编号匹配原文件名，可省略扩展名。选过素材时只匹配已选视频，未选择时匹配整个素材库。</p>
        <el-alert v-if="progress" type="info" :title="progress" :closable="false" />
        <details v-if="notes.length"><summary>导入提示 · {{ notes.length }} 条</summary>
          <p v-for="(note, i) in notes" :key="i">{{ note }}</p>
        </details>
        <el-table v-if="rows.length" :data="currentRows" max-height="395" row-key="material_id">
          <el-table-column label="原文件名" prop="filename" min-width="144" show-overflow-tooltip />
          <el-table-column label="标题 / 文案" min-width="232">
            <template #default="{ row }">
              <el-input v-model="row.title" placeholder="标题" :maxlength="30" show-word-limit />
              <el-input v-model="row.body" type="textarea" :rows="2" placeholder="文案（最多 1000 字）" />
            </template>
          </el-table-column>
          <el-table-column label="领域 / 话题" min-width="132">
            <template #default="{ row }">
              <el-input v-model="row.domain" placeholder="未分类" />
              <el-input v-model="row.topic" placeholder="#话题" />
            </template>
          </el-table-column>
          <el-table-column label="商品" min-width="160">
            <template #default="{ row }">
              <el-input v-model="row.product_name" placeholder="商品名称" />
              <el-input v-model="row.product_link" placeholder="淘宝 / 天猫链接" />
            </template>
          </el-table-column>
          <el-table-column width="66" label="操作">
            <template #default="{ row }"><el-button link type="danger" @click="remove(row)">移除</el-button></template>
          </el-table-column>
        </el-table>
        <div v-else class="empty" @click="openPicker">
          <el-icon :size="26"><VideoCamera /></el-icon>
          <strong>选择要分配的视频</strong>
          <span>可直接填写文案，也可导入 Excel 或 CSV</span>
        </div>
        <div v-if="rows.length" class="bar bottom">
          <el-button link @click="clearRows">清空计划</el-button>
          <el-pagination v-if="rows.length > 20" v-model:current-page="page" :total="rows.length"
            :page-size="20" layout="prev,pager,next" />
        </div>
      </section>

      <div class="grid">
        <section>
          <div class="bar"><h2>分配账号 <small>{{ selected.length }} / {{ accounts.length }}</small></h2>
            <el-button link type="primary" @click="toggleAccounts">全选 / 取消</el-button>
            <router-link to="/account-management">管理账号</router-link>
          </div>
          <p>只使用已登录的光合账号。可限定领域，留空自动分配。</p>
          <div v-if="!accounts.length" class="empty">请先在账号管理添加淘宝光合账号</div>
          <div class="accounts">
            <div v-for="a in accounts" :key="a.id" class="account">
              <el-checkbox v-model="selected" :value="a.id" :disabled="a.status !== 1">
                {{ a.name }} <small>#{{ a.id }} {{ a.status === 1 ? '' : '登录失效' }}</small>
              </el-checkbox>
              <el-select v-model="presets[a.id]" multiple filterable allow-create collapse-tags collapse-tags-tooltip
                :disabled="!selected.includes(a.id)" placeholder="自动分配">
                <el-option v-for="d in domains" :key="d" :label="d" :value="d" />
              </el-select>
            </div>
          </div>
        </section>

        <section>
          <h2>分批与发布设置</h2>
          <div class="fields">
            <label v-for="f in numbers" :key="f.key">{{ f.label }}
              <el-input-number v-model="opts[f.key]" controls-position="right" :min="1" :max="f.max" :precision="0" />
            </label>
          </div>
          <p>每条视频只分配一次。无链接的视频在同领域内按一个商品计。</p>
          <label class="claim">创作者声明
            <el-select v-model="opts.declaration" placeholder="请选择声明">
              <el-option v-for="d in declarations" :key="d" :label="d" :value="d" />
            </el-select>
          </label>
          <el-checkbox v-model="opts.link_product">必须关联商品</el-checkbox>
          <el-checkbox v-model="opts.join_topic">参与话题活动</el-checkbox>
          <p v-if="opts.link_product">商品 ID 校验失败会阻止整批提交。</p>
        </section>
      </div>

      <section v-if="preview">
        <h2>分配明细 <small>{{ preview.items.length }} 条 · {{ groups }} 批</small></h2>
        <p v-for="note in preview.notes" :key="note">{{ note }}</p>
        <el-table :data="preview.items" max-height="350">
          <el-table-column prop="account" label="账号" />
          <el-table-column prop="batch" label="批次" width="70" />
          <el-table-column prop="filename" label="视频" show-overflow-tooltip />
          <el-table-column prop="title" label="标题" show-overflow-tooltip />
          <el-table-column prop="domain" label="领域" width="104" />
          <el-table-column prop="product_id" label="商品 ID" show-overflow-tooltip />
        </el-table>
      </section>

      <footer class="bar">
        <div class="grow">
          <el-switch v-model="opts.dry_run" active-text="演练模式" />
          <p>{{ opts.dry_run ? '会上传视频并校验表单，不提交发布。' : '正式模式会向淘宝光合提交作品。' }}</p>
        </div>
        <el-button @click="makePlan" :disabled="busy || !rows.length || !selected.length">预览分配</el-button>
        <el-button :type="opts.dry_run ? 'primary' : 'danger'" :disabled="busy || !preview?.items.length" @click="start">
          {{ opts.dry_run ? '开始演练' : '确认发布' }}{{ preview ? ' · ' + preview.items.length + ' 条' : '' }}
        </el-button>
      </footer>
    </template>

    <section v-else>
      <div class="bar">
        <h2>运行记录</h2>
        <el-select v-model="rid" style="width:245px" placeholder="选择记录" @change="refresh">
          <el-option v-for="r in runs" :key="r.id" :value="r.id" :label="r.created + (r.status === 'done' ? '' : ' · 执行中')" />
        </el-select>
        <el-button @click="history()">刷新</el-button>
        <el-button v-if="run" @click="download(run.id)">导出结果表</el-button>
      </div>
      <template v-if="run">
        <div class="bar summary">
          <el-tag :type="run.options.dry_run ? 'info' : 'warning'">{{ run.options.dry_run ? '演练' : '正式' }}</el-tag>
          <span class="grow">{{ summary }}</span>
          <el-button v-if="run.status !== 'done'" type="danger" plain @click="cancel">取消运行</el-button>
          <el-button v-else-if="retryable.length" @click="restore">重新规划失败及取消项</el-button>
        </div>
        <p v-if="run.status === 'done' && run.options.dry_run">演练截图显示每批结束时的表单，上传可能在光合留下草稿。</p>
        <p v-if="run.message">{{ run.message }}</p>
        <el-table :data="run.items" max-height="580">
          <el-table-column prop="account" label="账号" min-width="115" />
          <el-table-column prop="batch" label="批次" width="68" />
          <el-table-column prop="filename" label="视频" min-width="104" show-overflow-tooltip />
          <el-table-column label="状态" width="118">
            <template #default="{ row }">
              <el-tag :type="tag(row.status)">{{ states[row.status] }}</el-tag>
              <el-button v-if="row.status === 'unknown' && run.status === 'done'" link type="primary" @click="resolve(row)">核实结果</el-button>
            </template>
          </el-table-column>
          <el-table-column label="消息" min-width="180">
            <template #default="{ row }">
              {{ row.message }}
              <a v-if="row.screenshot" :href="apiRoot + base + '/runs/' + row.run_id + '/screenshot/' + row.id"
                 target="_blank" rel="noopener">查看批次截图</a>
            </template>
          </el-table-column>
          <el-table-column prop="publish_id" label="视频 ID" min-width="142" />
        </el-table>
      </template>
      <el-empty v-else description="暂无光合批量运行记录" />
    </section>

    <el-dialog v-model="picker" title="选择视频素材" width="min(760px, 92vw)" append-to-body>
      <el-input v-model="keyword" clearable placeholder="按文件名搜索，按回车确认" @keyup.enter="search(1)" @clear="search(1)" />
      <el-table ref="table" :data="materials" row-key="id" height="375" @selection-change="chosen = $event">
        <el-table-column type="selection" reserve-selection :selectable="m => !ids.has(m.id)" />
        <el-table-column label="文件名" prop="original_filename" show-overflow-tooltip />
        <el-table-column label="入库时间" prop="upload_time" width="175" />
        <el-table-column label="大小" width="110"><template #default="{ row }">{{ (row.file_size / 1048576).toFixed(1) }} MB</template></el-table-column>
      </el-table>
      <el-pagination v-model:current-page="matPage" :page-size="24" :total="total" layout="total,prev,pager,next" @current-change="search" />
      <template #footer>
        <el-button @click="picker = false">取消</el-button>
        <el-button type="primary" :disabled="!chosen.length" @click="addChosen">添加 {{ chosen.length }} 条</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, reactive, computed, watch, onMounted, onUnmounted, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import { VideoCamera } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { http } from '@/utils/request'
import { materialsApi } from '@/api/materials'

const route = useRoute()
const outdated = ref(false)
const apiRoot = import.meta.env.VITE_API_BASE_URL || ''
const base = '/api/taobao_guanghe/batch'
const tab = ref('plan'), busy = ref(false), progress = ref(''), preview = ref(null)
const sheetInput = ref(), folderInput = ref(), page = ref(1), rows = ref([]), notes = ref([])
const picker = ref(false), keyword = ref(''), materials = ref([]), table = ref()
const chosen = ref([]), total = ref(0), matPage = ref(1)
const accounts = ref([]), declarations = ref([]), states = ref({}), selected = ref([])
const presets = reactive({})
try { Object.assign(presets, JSON.parse(localStorage.getItem('guanghe.domains') || '{}')) } catch { /* 无有效预设 */ }
const numbers = [
  { label: '每账号商品数', key: 'products', max: 1000 },
  { label: '每品视频数', key: 'videos', max: 1000 },
  { label: '每批视频数', key: 'batch_size', max: 100 },
  { label: '标题上限', key: 'title_limit', max: 30 },
]
const opts = reactive({ products: 1, videos: 5, batch_size: 5, title_limit: 20,
  dry_run: true, link_product: false, join_topic: false, declaration: '' })
const currentRows = computed(() => rows.value.slice((page.value - 1) * 20, page.value * 20))
const ids = computed(() => new Set(rows.value.map(r => r.material_id)))
const domains = computed(() => [...new Set(rows.value.map(r => r.domain?.trim() || '未分类'))])
const groups = computed(() => new Set(preview.value.items.map(r => r.account_id + '/' + r.batch)).size)
const payload = () => ({ ...opts, accounts: selected.value.map(id => ({ id, domains: presets[id] || [] })), rows: rows.value })
watch([rows, opts, presets, selected], () => { preview.value = null }, { deep: true })
watch(presets, () => localStorage.setItem('guanghe.domains', JSON.stringify(presets)))
function toggleAccounts() {
  const usable = accounts.value.filter(a => a.status === 1)
  selected.value = selected.value.length === usable.length ? [] : usable.map(a => a.id)
}
function remove(row) {
  rows.value = rows.value.filter(r => r !== row)
  page.value = Math.max(1, Math.min(page.value, Math.ceil(rows.value.length / 20)))
}
async function ask(text, title) {
  return ElMessageBox.confirm(text, title, { type: 'warning', confirmButtonText: '确认', cancelButtonText: '取消' })
    .then(() => true).catch(() => false)
}
async function clearRows() {
  if (!await ask('清空已选视频和填写的文案？素材库文件会保留。', '清空计划')) return
  rows.value = []
  notes.value = []
  page.value = 1
}
function add(m) {
  if (!ids.value.has(m.id)) {
    rows.value.push({ material_id: m.id, filename: m.original_filename, title: '', body: '' })
  }
}
async function openPicker() {
  picker.value = true
  await nextTick()
  table.value?.clearSelection()
  await search(1)
}
async function search(p) {
  matPage.value = p
  const { data } = await materialsApi.list({ type: 'video', page: p, page_size: 24, keyword: keyword.value })
  materials.value = data.items
  total.value = data.total
}
function addChosen() {
  chosen.value.forEach(add)
  picker.value = false
}
async function importFolder(event) {
  const files = [...event.target.files].filter(f => /\.(mp4|mov|m4v|avi|mkv|wmv|flv|mpeg|mpg|3gp|f4v|m2t|mts|rmvb|vob)$/i.test(f.name))
  event.target.value = ''
  if (!files.length) return ElMessage.warning('没有找到支持的视频')
  if (!await ask('将 ' + files.length + ' 个视频上传到千帆素材库并加入计划，同名文件也会新建素材。', '文件夹入库')) return
  busy.value = true
  try {
    for (const [i, file] of files.entries()) {
      progress.value = '正在入库 ' + (i + 1) + '/' + files.length + ' · ' + file.name
      const form = new FormData()
      form.append('file', file, file.name)
      const { data } = await materialsApi.upload(form)
      add(data)
    }
  } finally { progress.value = ''; busy.value = false }
}
async function importSheet(event) {
  const file = event.target.files[0]
  event.target.value = ''
  if (!file) return
  const form = new FormData()
  form.append('file', file)
  ids.value.forEach(id => form.append('ids', id))
  busy.value = true
  try {
    const { data } = await http.upload(base + '/import', form)
    notes.value = data.notes
    if (!data.rows.length) return ElMessage.warning('没有匹配的可用素材')
    if (rows.value.length && !await ask('匹配到 ' + data.rows.length + ' 条视频，用匹配结果替换当前计划？', '导入表格')) return
    rows.value = data.rows
    page.value = 1
  } finally { busy.value = false }
}
function download(id) {
  const url = base + (id ? '/runs/' + id + '/export' : '/template')
  const a = document.createElement('a')
  a.href = apiRoot + url
  a.download = 'guanghe.xlsx'
  a.click()
}
async function makePlan() {
  if (!opts.declaration) return ElMessage.warning('请先选择创作者声明')
  busy.value = true
  preview.value = null
  const sent = JSON.stringify(payload())
  try {
    const { data } = await http.post(base + '/preview', JSON.parse(sent))
    if (JSON.stringify(payload()) === sent) preview.value = data
  } finally { busy.value = false }
}
async function start() {
  const plan = preview.value
  const count = plan.items.length
  const message = opts.dry_run ? '演练会实际上传 ' + count + ' 条视频并填写表单，可能产生草稿。不会点击发布。'
    : '将通过 ' + new Set(plan.items.map(i => i.account_id)).size + ' 个账号正式提交 ' + count + ' 条视频。已提交的作品无法通过取消任务撤回。'
  if (!await ask(message, opts.dry_run ? '确认演练' : '确认正式发布') || preview.value !== plan) return
  busy.value = true
  try {
    const { data } = await http.post(base + '/runs', { ...payload(), digest: plan.digest, confirm: !opts.dry_run })
    preview.value = null
    opts.dry_run = true
    tab.value = 'runs'
    await history(data.id)
  } finally { busy.value = false }
}
const runs = ref([]), rid = ref(''), run = ref(null)
const retryable = computed(() => run.value?.items.filter(i => ['failed', 'cancelled'].includes(i.status)) || [])
const summary = computed(() => {
  const counts = {}
  for (const r of run.value.items) counts[r.status] = (counts[r.status] || 0) + 1
  return Object.entries(counts).map(([s, n]) => states.value[s] + ' ' + n).join(' · ')
})
function tag(status) {
  return ({ success: 'success', filled: 'success', failed: 'danger', unknown: 'warning', skipped: 'warning' })[status] || 'info'
}
let timer, disposed = false
async function history(id) {
  runs.value = (await http.get(base + '/runs')).data
  rid.value = id || rid.value || runs.value[0]?.id
  if (rid.value) await refresh()
}
async function refresh() {
  clearTimeout(timer)
  const id = rid.value
  const { data } = await http.get(base + '/runs/' + id)
  if (id !== rid.value || disposed) return
  run.value = data
  if (data.status !== 'done') timer = setTimeout(refresh, 2000)
}
async function cancel() {
  if (await ask('停止后续操作？已提交的批次仍需核实。', '取消运行')) {
    await http.post(base + '/runs/' + run.value.id + '/cancel', {})
    ElMessage.success('已请求取消')
  }
}
async function resolve(row) {
  const result = await ElMessageBox.prompt('请先在光合后台核实。已发布请填视频 ID，确认未发布请输入“未发布”。',
    '核实 ' + row.filename, { inputPattern: /^(未发布|[0-9]+)$/, inputValue: row.publish_id || '' }).catch(() => null)
  if (!result) return
  const no = result.value === '未发布'
  await http.post(base + '/runs/' + row.run_id + '/resolve',
    { id: row.id, unpublished: no, publish_id: no ? '' : result.value })
  await refresh()
}
async function restore() {
  if (!await ask('替换当前计划并重新分配失败或取消的视频？请重新预览并确认账号。', '重新规划')) return
  rows.value = retryable.value.map(i => ({ ...i }))
  selected.value = [...new Set(rows.value.map(i => i.account_id))]
  Object.assign(opts, run.value.options, { dry_run: true })
  page.value = 1
  notes.value = []
  tab.value = 'plan'
}
onMounted(async () => {
  const response = await http.get(base + '/options').catch(error => {
    if (error.response?.status === 404) outdated.value = true
    return null
  })
  if (!response) return
  const { data } = response
  accounts.value = data.accounts
  declarations.value = data.declarations
  states.value = data.states
  const requested = String(route.query.run || '')
  await history(/^[a-f0-9]{32}$/.test(requested) ? requested : '')
  if (route.query.tab === 'runs' || (run.value && run.value.status !== 'done')) tab.value = 'runs'
})
onUnmounted(() => { disposed = true; clearTimeout(timer) })
</script>

<style scoped>
.gh { padding: 22px 24px; grid-template-columns: minmax(0,1fr); max-width: 1540px; margin: auto; display: grid; gap: 18px; color: var(--text-primary); font-size: 14px; }
header, .bar, .account, .claim, .summary { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
header img { width: 44px; height: 44px; border-radius: 12px; }
h1 { font-size: 21px; font-weight: 650; }
h2 { font-size: 16px; font-weight: 600; flex: 1; min-width: 128px; }
.grow { flex: 1; }
p, small, .empty { color: var(--text-secondary); font-size: 13px; font-weight: 400; line-height: 1.6; }
p { margin: 8px 0 12px; }
header p, footer p { margin: 2px 0 0; }
small { margin-left: 6px; }
a { color: var(--el-color-primary); text-decoration: none; }
section, footer { border: 1px solid var(--border); border-radius: 16px; padding: 20px; min-width: 0; background: var(--surface); }
.empty { display: grid; gap: 6px; place-items: center; padding: 25px; border: 1px dashed var(--border-active); border-radius: 10px; cursor: pointer; }
.empty:hover { background: var(--surface-hover); }
.empty .el-icon { color: var(--el-color-primary); }
.empty strong { color: var(--text-primary); font-size: 15px; }
.grid { display: grid; grid-template-columns: minmax(0,1fr) minmax(410px,1fr); gap: 18px; }
.accounts { max-height: 305px; overflow: auto; }
.account { border-top: 1px solid var(--border); padding: 10px 0; }
.account .el-checkbox { flex: 1; margin: 0; }
.account .el-select { width: 48%; }
.fields { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px 16px; margin: 16px 0; }
.fields label { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 13px; }
.el-input-number { width: 94px; }
.claim { margin-bottom: 8px; }
.claim .el-select { flex: 1; }
.bar .el-button { margin: 0; }
.el-table { margin-top: 14px; }
.el-table .el-input { margin: 3px 0; }
.bottom { justify-content: space-between; margin-top: 8px; }
details { color: var(--el-color-warning); cursor: pointer; margin-bottom: 12px; }
.summary { margin-top: 18px; }
footer { position: sticky; bottom: 0; background: var(--bg-elevated); z-index: 4; box-shadow: var(--shadow-card); padding: 12px 20px; }
@media (max-width: 1100px) { .grid { grid-template-columns: minmax(0,1fr); } }
@media (max-width: 640px) { .fields { grid-template-columns: 1fr; } }
</style>
