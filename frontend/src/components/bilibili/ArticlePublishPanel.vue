<template>
  <div class="bilibili-article-panel">
    <div v-if="accountId && hasAccountOverride(accountId)" style="grid-column: 1 / -1; margin-bottom: 12px;">
      <el-button size="small" @click="resetOverride">恢复为渠道默认</el-button>
    </div>

    <div class="setting-card">
      <div class="setting-label">可见范围</div>
      <div class="setting-hint">默认所有人可见；仅自己可见不支持分享与商业推广</div>
      <el-radio-group v-model="form.biliVisibility" :disabled="disabled">
        <el-radio value="所有人可见">所有人可见</el-radio>
        <el-radio value="仅自己可见">仅自己可见</el-radio>
      </el-radio-group>
    </div>

    <div class="setting-card">
      <div class="setting-label">创作声明</div>
      <div class="setting-hint">可选，对应 B 站专栏发布设置中的复选框</div>
      <div style="display: flex; flex-direction: column; gap: 8px;">
        <el-checkbox v-model="form.biliOriginal" :disabled="disabled">
          声明此文章为原创，未经授权禁止转载
        </el-checkbox>
        <el-checkbox v-model="form.biliAiDeclaration" :disabled="disabled">
          AI辅助创作声明（图片将标识 AI 合成技术）
        </el-checkbox>
      </div>
    </div>

    <div class="setting-card">
      <div class="setting-label">评论设置</div>
      <div class="setting-hint">默认开启评论、关闭精选评论</div>
      <div style="display: flex; gap: 20px; align-items: center;">
        <el-checkbox v-model="form.biliCommentEnabled" :disabled="disabled">允许评论</el-checkbox>
        <el-checkbox v-model="form.biliSelectedComment" :disabled="disabled">精选评论</el-checkbox>
      </div>
    </div>

    <div class="setting-card">
      <div class="setting-label">参与话题</div>
      <div class="setting-hint">可选。B 站专栏单选 1 个话题，可填多个候选词按顺序搜索，命中第一个即选中</div>
      <el-select
        v-model="form.topics"
        multiple filterable allow-create default-first-option
        :reserve-keyword="false"
        placeholder="输入话题关键词后回车"
        :disabled="disabled"
        style="width: 100%;"
      >
        <el-option v-for="t in form.topics" :key="t" :label="t" :value="t" />
      </el-select>
    </div>

    <div class="setting-card setting-card--full">
      <div class="setting-label">B 站专栏说明</div>
      <div class="setting-hint">
        标题建议 30 字以内（上限 50 字），正文图片将自动上传至 B 站图床。
        自定义封面默认保持关闭（由 B 站自动截取正文开头文字作为封面）。
        注意账号等级每日上限：LV1-3 每天 1 篇，LV4-6 每天 5 篇。
      </div>
    </div>
  </div>
</template>

<script setup>
import { useAccountStore } from '@/stores/account'
import { articlePublishApi } from '@/api/articlePublish'
import { useChannelForm } from '@/composables/useChannelForm'

const props = defineProps({
  accountId: { type: [Number, Object], default: null },
  disabled: { type: Boolean, default: false },
})

const emit = defineEmits(['config-changed', 'publish-result'])

const accountStore = useAccountStore()

const BILIBILI_ARTICLE_DEFAULTS = {
  biliVisibility: '所有人可见',
  biliOriginal: false,
  biliAiDeclaration: false,
  biliCommentEnabled: true,
  biliSelectedComment: false,
  topics: [],
}

const { form, hasAccountOverride, resetOverride, publicApi } = useChannelForm(
  BILIBILI_ARTICLE_DEFAULTS,
  { props, emit },
  {
    publishFn: async (accountId, accountName, commonData, merged, extra) => {
      const account = accountStore.accounts.find(a => a.id === accountId)
      if (!account) {
        emit('publish-result', { accountName, status: 'fail', message: '账号不存在' })
        return
      }
      try {
        await articlePublishApi.publish({
          batchId: extra?.batchId,
          account_configs: {
            account_id: accountId,
            account_name: accountName,
            platform: 'bilibili',
            filePath: account.filePath,
            articleTitle: commonData.articleTitle,
            articleHtml: commonData.articleHtml,
            biliVisibility: merged.biliVisibility || '所有人可见',
            biliOriginal: !!merged.biliOriginal,
            biliAiDeclaration: !!merged.biliAiDeclaration,
            biliCommentEnabled: merged.biliCommentEnabled !== false,
            biliSelectedComment: !!merged.biliSelectedComment,
            topics: merged.topics || [],
            isDraft: extra?.isDraft ?? false,
            dryRun: extra?.dryRun ?? false,
          },
        })
        emit('publish-result', { accountName, status: 'success', message: '发布成功' })
      } catch (e) {
        emit('publish-result', {
          accountName,
          status: 'fail',
          message: e?.response?.data?.msg || e?.message || '发布失败',
        })
      }
    },
  },
)

defineExpose(publicApi)
</script>

<style scoped>
.bilibili-article-panel {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

.setting-card--full {
  grid-column: 1 / -1;
}
</style>
