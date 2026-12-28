<template>
  <el-dialog
    :model-value="visible"
    :title="allowCancel ? '切换当前用户名' : '首次使用 · 请设置用户名'"
    width="440px"
    align-center
    :close-on-click-modal="allowCancel"
    :close-on-press-escape="allowCancel"
    :show-close="allowCancel"
    @close="handleClose"
  >
    <div class="ws-login-body">
      <p class="ws-login-desc">
        每台电脑按登录用户名独立管理自己的平台账号、草稿、素材与发布历史。无需密码，输入新用户名将自动创建，输入或点击已有用户名即可进入。
      </p>

      <el-input
        ref="inputRef"
        v-model="usernameInput"
        placeholder="请输入用户名（例如：电脑A、运营小王）"
        maxlength="40"
        clearable
        size="large"
        @keyup.enter="handleSubmit"
      >
        <template #prefix>
          <el-icon><User /></el-icon>
        </template>
      </el-input>

      <div v-if="users.length > 0" class="ws-existing">
        <div class="ws-existing-label">已有用户名（点击快速填入）：</div>
        <div class="ws-existing-list">
          <button
            v-for="u in users"
            :key="u.username"
            type="button"
            class="ws-user-chip"
            :class="{ active: usernameInput.trim() === u.username }"
            @click="selectExisting(u.username)"
          >
            <span class="chip-name">{{ u.username }}</span>
            <span class="chip-count">{{ u.account_count || 0 }} 账号</span>
          </button>
        </div>
      </div>
    </div>

    <template #footer>
      <el-button v-if="allowCancel" @click="handleClose">取消</el-button>
      <el-button
        type="primary"
        :loading="submitting"
        :disabled="!usernameInput.trim()"
        @click="handleSubmit"
      >
        {{ isExistingUser ? '登录进入' : '创建并进入' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref, computed, watch, nextTick } from 'vue'
import { User } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { http, setWorkspaceUser } from '@/utils/request'

const props = defineProps({
  visible: { type: Boolean, default: false },
  allowCancel: { type: Boolean, default: false },
  currentUsername: { type: String, default: '' },
  users: { type: Array, default: () => [] }
})

const emit = defineEmits(['update:visible', 'logged-in'])

const inputRef = ref(null)
const usernameInput = ref('')
const submitting = ref(false)

const isExistingUser = computed(() => {
  const val = usernameInput.value.trim()
  return props.users.some((u) => u.username === val)
})

watch(
  () => props.visible,
  (val) => {
    if (val) {
      usernameInput.value = props.currentUsername || ''
      nextTick(() => {
        inputRef.value?.focus?.()
      })
    }
  }
)

function selectExisting(name) {
  usernameInput.value = name
}

function handleClose() {
  if (!props.allowCancel) return
  emit('update:visible', false)
}

async function handleSubmit() {
  const clean = usernameInput.value.trim()
  if (!clean) {
    ElMessage.warning('请输入用户名')
    return
  }
  submitting.value = true
  try {
    const res = await http.post('/api/workspace/login', { username: clean })
    const loggedUser = res?.data?.username || clean
    setWorkspaceUser(loggedUser)
    ElMessage.success(res?.data?.is_new ? `欢迎，已创建用户「${loggedUser}」` : `已切换到用户「${loggedUser}」`)
    emit('logged-in', {
      username: loggedUser,
      users: res?.data?.users || props.users
    })
    emit('update:visible', false)
  } catch {
    // 拦截器已弹出错误提示
  } finally {
    submitting.value = false
  }
}
</script>

<style lang="scss" scoped>
.ws-login-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.ws-login-desc {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
}

.ws-existing {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.ws-existing-label {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.ws-existing-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  max-height: 150px;
  overflow-y: auto;
}

.ws-user-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 999px;
  border: 1px solid var(--el-border-color);
  background: var(--el-fill-color-light);
  color: var(--el-text-color-primary);
  font-size: 12px;
  cursor: pointer;
  transition: all 0.15s ease;

  &:hover {
    border-color: var(--el-color-primary);
    color: var(--el-color-primary);
  }

  &.active {
    border-color: var(--el-color-primary);
    background: var(--el-color-primary-light-9);
    color: var(--el-color-primary);
    font-weight: 600;
  }

  .chip-count {
    font-size: 11px;
    opacity: 0.7;
  }
}
</style>
