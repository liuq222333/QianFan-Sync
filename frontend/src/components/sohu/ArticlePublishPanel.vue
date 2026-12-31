<template>
  <div class="sohu-article-panel">
    <div v-if="accountId && hasAccountOverride(accountId)" style="grid-column: 1 / -1; margin-bottom: 12px;">
      <el-button size="small" @click="resetOverride">恢复为渠道默认</el-button>
    </div>

    <div class="setting-card">
      <div class="setting-label">必选声明</div>
      <div class="setting-hint">搜狐号发文必填项，默认「无需声明」</div>
      <el-select v-model="form.creationDeclaration" placeholder="选择必选声明" :disabled="disabled" style="width: 100%;">
        <el-option v-for="opt in declarationOptions" :key="opt" :label="opt" :value="opt" />
      </el-select>
    </div>

    <div class="setting-card">
      <div class="setting-label">可见范围</div>
      <div class="setting-hint">默认公开可读</div>
      <el-checkbox v-model="form.sohuLoginRequired" :disabled="disabled">
        必须登录才能查看全文
      </el-checkbox>
    </div>

    <div class="setting-card setting-card--full">
      <div class="setting-label">搜狐号文章说明</div>
      <div class="setting-hint">
        标题要求 5–72 字，正文图片将自动上传至搜狐号图床。
        未单独设置封面时，搜狐号会自动从正文摘取图片作为封面。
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

const declarationOptions = [
  '无需声明',
  '含有虚构演绎内容',
  '含有AI生成内容',
  '含有营销信息',
  '内容为转载',
  '内容为个人观点',
]

const SOHU_ARTICLE_DEFAULTS = {
  creationDeclaration: '无需声明',
  sohuLoginRequired: false,
}

const { form, hasAccountOverride, resetOverride, publicApi } = useChannelForm(
  SOHU_ARTICLE_DEFAULTS,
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
            platform: 'sohu',
            filePath: account.filePath,
            articleTitle: commonData.articleTitle,
            articleHtml: commonData.articleHtml,
            creationDeclaration: merged.creationDeclaration || '无需声明',
            sohuLoginRequired: !!merged.sohuLoginRequired,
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
.sohu-article-panel {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

.setting-card--full {
  grid-column: 1 / -1;
}
</style>
