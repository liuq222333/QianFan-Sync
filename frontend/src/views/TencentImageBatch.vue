<template>
  <div class="tb-page">
    <header class="tb-header">
      <div class="tb-title-box">
        <h1>批量图文发布</h1>
        <p>自动读取腾讯文档「改写后文案 / 封面标题 / 话题 / 配图」，按平台全选已登录账号批量分发，并支持回写账号与链接。</p>
      </div>
      <div class="tb-header-actions">
        <template v-if="nodeInfo.db_mode === 'postgres'">
          <el-tag type="info" effect="plain" size="large">
            本机：{{ nodeInfo.worker_id || nodeInfo.node_id }}
          </el-tag>
          <el-tag
            v-if="nodeInfo.is_writeback_master"
            type="success"
            effect="light"
            size="large"
          >
            回写主节点（本机）
          </el-tag>
          <el-tag
            v-else-if="nodeInfo.writeback_master_node"
            type="info"
            effect="light"
            size="large"
          >
            回写主节点：{{ nodeInfo.writeback_master_node }}
          </el-tag>
          <el-tag v-else type="warning" effect="light" size="large">
            未指定回写主节点
          </el-tag>
          <el-button
            size="small"
            :type="nodeInfo.is_writeback_master ? 'default' : 'warning'"
            plain
            :loading="wbMasterLoading"
            @click="handleToggleWritebackMaster(!nodeInfo.is_writeback_master)"
          >
            {{ nodeInfo.is_writeback_master ? '取消本机回写' : '设本机为回写主节点' }}
          </el-button>
        </template>
        <template v-if="nodeInfo.db_mode !== 'postgres' || nodeInfo.is_writeback_master">
          <el-tag :type="authTagType" effect="light" size="large">
            腾讯回写：{{ authText }}
          </el-tag>
          <el-button size="small" :loading="authLoading" @click="handleCheckAuth">检测登录态</el-button>
          <el-button size="small" type="primary" plain @click="handleOpenLogin">登录腾讯文档</el-button>
        </template>
        <el-radio-group v-model="activeTab" size="default">
          <el-radio-button value="plan">发布计划</el-radio-button>
          <el-radio-button value="runs" @click="loadRuns">运行记录</el-radio-button>
          <el-radio-button value="failed">失败任务</el-radio-button>
        </el-radio-group>
      </div>
    </header>

    <el-alert
      v-if="autoWritebackDaemon.paused_auth && (nodeInfo.db_mode !== 'postgres' || nodeInfo.is_writeback_master)"
      type="warning"
      show-icon
      :closable="false"
      title="后台自动补写腾讯文档已暂停：腾讯文档登录态已过期，请点击右上角「登录腾讯文档」重新登录后自动恢复补写。"
    />
    <el-alert
      v-else-if="nodeInfo.db_mode === 'postgres' && !nodeInfo.writeback_master_node"
      type="warning"
      show-icon
      :closable="false"
      title="多机共享数据库模式下尚未指定腾讯文档回写主节点：当前各电脑发布记录仅入库，不会自动回填腾讯文档。请在负责回写的电脑右上角点击「设本机为回写主节点」并登录腾讯文档。"
    />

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

        <div class="tb-xhs-bar">
          <div class="tb-xhs-pools">
            <span class="tb-xhs-label">小红书双内容池：</span>
            <template v-if="xhsPoolSummary">
              <el-tag size="small" type="success" effect="light">
                软广·可发 {{ xhsPoolSummary.personal_ok }}
              </el-tag>
              <el-tag size="small" type="warning" effect="light">
                软广·禁小红书 {{ xhsPoolSummary.personal_blocked }}
              </el-tag>
              <el-tag size="small" type="success" effect="plain">
                硬广·可发 {{ xhsPoolSummary.enterprise_ok }}
              </el-tag>
              <el-tag size="small" type="warning" effect="plain">
                硬广·禁小红书 {{ xhsPoolSummary.enterprise_blocked }}
              </el-tag>
              <el-tag
                v-if="(xhsPoolSummary.unknown_ok || 0) + (xhsPoolSummary.unknown_blocked || 0) > 0"
                size="small"
                type="info"
                effect="plain"
              >
                未分类 {{ xhsPoolSummary.unknown_ok }}可发 / {{ xhsPoolSummary.unknown_blocked }}禁发
              </el-tag>
            </template>
            <span v-else class="tb-muted">拉取表格后自动按外站词拆分</span>
          </div>
          <el-button link type="primary" size="small" @click="xhsKeywordsEditorOpen = !xhsKeywordsEditorOpen">
            {{ xhsKeywordsEditorOpen ? '收起' : '配置' }}小红书外站屏蔽词（{{ xhsKeywordsList.length }}）
          </el-button>
        </div>

        <div v-if="xhsKeywordsEditorOpen" class="tb-xhs-editor">
          <el-input
            v-model="xhsKeywordsText"
            type="textarea"
            :rows="2"
            placeholder="多个关键词用逗号、顿号或换行分隔，命中任意词将自动归入「禁小红书」队列（仅发其他平台）"
          />
          <div class="tb-xhs-editor-actions">
            <span class="tb-muted">大小写不敏感匹配「封面标题 / 改写后文案 / 话题文案」，无需在腾讯文档新增列。</span>
            <div class="tb-bar-right">
              <el-button size="small" :loading="xhsKeywordsSaving" @click="handleResetXhsKeywords">
                恢复默认词表
              </el-button>
              <el-button size="small" type="primary" :loading="xhsKeywordsSaving" @click="handleSaveXhsKeywords">
                保存并重新分类
              </el-button>
            </div>
          </div>
        </div>
      </section>

      <!-- 连续自动托管控制台（支持 6 天阶梯随机发文量 + 主/备用时间段随机定时 + 三层防风控间隔） -->
      <section class="tb-card tb-autopilot-card" :class="{ running: autopilotState.running }">
        <div class="tb-bar">
          <div class="tb-ap-title-row">
            <h2>连续自动托管</h2>
            <el-tag :type="autopilotTagType" effect="dark" size="small">
              {{ autopilotPhaseLabel }}
            </el-tag>
            <el-tag type="success" effect="plain" size="small">
              自动回写链接：后台每 90 秒自动补写
            </el-tag>
          </div>
          <div class="tb-bar-right">
            <el-button size="small" :loading="autopilotLoading" @click="handleSaveAutopilotConfig">
              保存托管参数
            </el-button>
            <el-button
              v-if="autopilotConfig.schedule_mode === 'time_windows'"
              size="small"
              plain
              :loading="autopilotLoading"
              @click="handleRegenerateSchedule"
            >
              重新生成今日时间表
            </el-button>
            <el-button
              v-if="autopilotState.running"
              size="small"
              type="primary"
              plain
              :disabled="autopilotState.phase === 'running_round'"
              @click="handleTriggerAutopilotNow"
            >
              跳过等待立即发一轮
            </el-button>
            <el-button
              v-if="autopilotState.running"
              size="small"
              type="danger"
              :loading="autopilotLoading"
              @click="handleStopAutopilot"
            >
              停止托管
            </el-button>
            <el-button
              v-else
              size="small"
              type="success"
              :loading="autopilotLoading"
              @click="handleStartAutopilot"
            >
              开启连续自动托管
            </el-button>
          </div>
        </div>

        <!-- 调度方式与阶梯配额模式 -->
        <div class="tb-ap-params">
          <div class="tb-ap-field">
            <label>调度规律</label>
            <el-radio-group v-model="autopilotConfig.schedule_mode" size="small">
              <el-radio-button value="time_windows">时间段随机定时</el-radio-button>
              <el-radio-button value="fixed_interval">固定间隔轮询</el-radio-button>
            </el-radio-group>
          </div>
          <div class="tb-ap-field">
            <label>每日篇数规则</label>
            <el-radio-group v-model="autopilotConfig.quota_mode" size="small">
              <el-radio-button value="ramp">6天阶梯随机(1-3 / 3-4 / 4-5)</el-radio-button>
              <el-radio-button value="fixed">固定上限</el-radio-button>
            </el-radio-group>
          </div>
          <div v-if="autopilotConfig.quota_mode === 'fixed'" class="tb-ap-field">
            <label>单账号上限/天</label>
            <el-input-number v-model="autopilotConfig.daily_limit" :min="1" :max="50" size="small" />
          </div>
          <div class="tb-ap-field">
            <el-checkbox v-model="autopilotConfig.only_unpublished_rows" size="small">
              仅发完全未发布行
            </el-checkbox>
          </div>
          <div class="tb-ap-field">
            <el-switch
              v-model="autopilotConfig.dry_run"
              size="small"
              active-text="演练"
              inactive-text="正式发布"
            />
          </div>
        </div>

        <!-- 主发送时间段 + 备用（其他）时间段 -->
        <div v-if="autopilotConfig.schedule_mode === 'time_windows'" class="tb-ap-windows-wrap">
          <div class="tb-ap-win-group">
            <div class="tb-ap-win-head">
              <span class="tb-ap-win-title">主发送时间段（每人每时段最多 1 次，首时段全员必发，其余随机分配）</span>
              <el-button link type="primary" size="small" @click="addTimeWindow('primary')">+ 添加时段</el-button>
            </div>
            <div class="tb-ap-win-list">
              <div
                v-for="(w, idx) in autopilotConfig.time_windows"
                :key="`tw-${idx}`"
                class="tb-ap-win-item"
              >
                <input v-model="w.start" type="time" class="tb-time-input" />
                <span>至</span>
                <input v-model="w.end" type="time" class="tb-time-input" />
                <el-button
                  v-if="autopilotConfig.time_windows.length > 1"
                  link
                  type="danger"
                  size="small"
                  @click="removeTimeWindow('primary', idx)"
                >
                  删除
                </el-button>
              </div>
            </div>
          </div>

          <div class="tb-ap-win-group">
            <div class="tb-ap-win-head">
              <span class="tb-ap-win-title">其他/备用时间段（与主时段合并计入总时段数，不可重叠）</span>
              <el-button link type="warning" size="small" @click="addTimeWindow('fallback')">+ 添加备用时段</el-button>
            </div>
            <div v-if="autopilotConfig.fallback_windows.length" class="tb-ap-win-list">
              <div
                v-for="(w, idx) in autopilotConfig.fallback_windows"
                :key="`fb-${idx}`"
                class="tb-ap-win-item fallback"
              >
                <input v-model="w.start" type="time" class="tb-time-input" />
                <span>至</span>
                <input v-model="w.end" type="time" class="tb-time-input" />
                <el-button
                  link
                  type="danger"
                  size="small"
                  @click="removeTimeWindow('fallback', idx)"
                >
                  删除
                </el-button>
              </div>
            </div>
            <span v-else class="tb-muted">未设置备用时间段（主时段放不下的任务将留待次日）</span>
          </div>
        </div>

        <!-- 三层间隔与防风控参数 -->
        <div class="tb-ap-params">
          <div v-if="autopilotConfig.schedule_mode === 'time_windows'" class="tb-ap-field">
            <label>相邻槽最小间隔(分)</label>
            <el-input-number v-model="autopilotConfig.min_slot_gap_min" :min="3" :max="120" size="small" />
          </div>
          <div class="tb-ap-field">
            <label>同人多平台间隔(分)</label>
            <el-input-number v-model="autopilotConfig.same_owner_interval_min" :min="0" :max="120" size="small" />
            <span class="tb-muted">+ 浮动</span>
            <el-input-number v-model="autopilotConfig.same_owner_jitter_min" :min="0" :max="30" size="small" />
            <span class="tb-muted">分</span>
          </div>
          <div class="tb-ap-field">
            <label>不同人员间隔(分)</label>
            <el-input-number v-model="autopilotConfig.between_owners_interval_min" :min="1" :max="1440" size="small" />
            <span class="tb-muted">+ 浮动</span>
            <el-input-number v-model="autopilotConfig.between_owners_jitter_min" :min="0" :max="60" size="small" />
            <span class="tb-muted">分</span>
          </div>
          <div class="tb-ap-field">
            <label>同账号发完间隔(分)</label>
            <el-input-number v-model="autopilotConfig.same_account_min_interval_min" :min="0" :max="1440" size="small" />
          </div>
          <div class="tb-ap-field">
            <label>空表巡检(分)</label>
            <el-input-number v-model="autopilotConfig.idle_poll_interval_min" :min="1" :max="240" size="small" />
          </div>
        </div>

        <div class="tb-ap-status-line">
          <span>{{ autopilotState.message }}</span>
          <span v-if="autopilotState.next_run_at" class="tb-ap-next">
            下次预计：{{ formatTime(autopilotState.next_run_at) }}
          </span>
          <el-button
            v-if="autopilotState.last_run_id"
            link
            type="primary"
            size="small"
            @click="jumpToRun(autopilotState.last_run_id)"
          >
            查看最近一轮详情
          </el-button>
        </div>

        <!-- 今日随机定时时间轴 -->
        <div
          v-if="autopilotConfig.schedule_mode === 'time_windows' && dailySchedule"
          class="tb-schedule-bar"
        >
          <div class="tb-schedule-head">
            <span class="tb-quota-label">今日定时时间表（{{ dailySchedule.day }}）：</span>
            <span class="tb-muted">
              共 {{ dailySchedule.summary?.total || 0 }} 轮（主时段 {{ dailySchedule.summary?.primary_count || 0 }} /
              备用时段 {{ dailySchedule.summary?.fallback_count || 0 }} · 待发 {{ dailySchedule.summary?.pending || 0 }} ·
              已发 {{ dailySchedule.summary?.done || 0 }}）
            </span>
            <el-tag
              v-if="(dailySchedule.summary?.unscheduled_count || 0) > 0"
              size="small"
              type="warning"
              effect="plain"
            >
              仍有 {{ dailySchedule.summary.unscheduled_count }} 轮超出今日时段，留待次日
            </el-tag>
          </div>
          <div v-if="dailySchedule.slots?.length" class="tb-slot-chips">
            <div
              v-for="sl in dailySchedule.slots"
              :key="sl.id"
              class="tb-slot-chip"
              :class="[`status-${sl.status}`, sl.window_type === 'fallback' ? 'is-fallback' : '']"
              :title="sl.note || `${sl.scheduled_at} · 时段${(sl.window_index ?? 0) + 1}(${sl.window_type === 'fallback' ? '备用时段' : '主时段'})${sl.owner_name ? ' · ' + sl.owner_name : ''}`"
            >
              <span class="tb-slot-time">{{ formatSlotClock(sl.scheduled_at) }}</span>
              <span v-if="sl.window_type === 'fallback'" class="tb-slot-badge">备</span>
              <span class="tb-slot-meta">
                {{ slotStatusShort(sl) }}
              </span>
            </div>
          </div>
          <div v-else class="tb-muted" style="margin-top: 4px">
            今日暂无待排入的发送时间槽（可能已达今日配额或今日主/备用时段均已结束）
          </div>
        </div>

        <div v-if="todayQuota.length" class="tb-quota-bar">
          <span class="tb-quota-label">
            今日账号配额{{ autopilotConfig.quota_mode === 'ramp' ? '（6天阶梯随机）' : '' }}
            <small class="tb-muted">（点击账号可切换跳过/恢复）</small>：
          </span>
          <div v-for="o in todayQuota" :key="o.owner_id" class="tb-quota-owner">
            <el-tag size="small" :type="o.owner_type === 'enterprise' ? 'warning' : 'success'" effect="light">
              {{ o.owner_type === 'enterprise' ? '企' : '个' }}·{{ o.owner_name }}
            </el-tag>
            <span
              v-for="a in o.accounts"
              :key="a.account_id"
              class="tb-quota-acc"
              :class="{
                clickable: a.valid,
                excluded: a.excluded,
                full: a.remaining === 0 && !a.excluded,
                invalid: !a.valid,
                cooling: Boolean(a.cooldown_until) && !a.excluded
              }"
              :title="`${a.account_name} · ${a.excluded ? '当前已跳过（点击恢复参与发布）' : '点击设为跳过'} · 历史已发 ${a.sent_days} 天 · 第${a.week_stage}周(${a.min_limit}~${a.max_limit}篇/天)${a.cooldown_until ? ' · 冷却至 ' + formatSlotClock(a.cooldown_until) : ''}`"
              @click="a.valid && handleToggleExcludeAccount(a.account_id, !a.excluded)"
            >
              {{ a.platform_name }}
              <small v-if="a.excluded" class="tb-quota-excl">已跳过</small>
              <template v-else>
                <small v-if="autopilotConfig.quota_mode === 'ramp'" class="tb-quota-stage">W{{ a.week_stage }}·{{ a.sent_days }}天</small>
                {{ a.used }}/{{ a.limit }}
                <small v-if="a.cooldown_until" class="tb-quota-cd">冷至{{ formatSlotClock(a.cooldown_until).slice(0, 5) }}</small>
              </template>
            </span>
          </div>
        </div>
      </section>

      <!-- 2. 平台与人员队列 + 发布选项 -->
      <div class="tb-grid">
        <section class="tb-card">
          <div class="tb-bar">
            <h2>
              2. 选择平台与归属调度
              <small v-if="dispatchMode === 'manual'">已选 {{ selectedAccountIds.length }} 个账号</small>
              <small v-else>已选 {{ selectedPlatforms.length }} 个平台</small>
            </h2>
            <div class="tb-bar-right">
              <el-radio-group v-model="dispatchMode" size="small" @change="onDispatchModeChange">
                <el-radio-button value="auto_fifo">自动归属 + FIFO队列</el-radio-button>
                <el-radio-button value="manual">手动选人 / 账号</el-radio-button>
              </el-radio-group>
              <el-button link type="primary" @click="refreshConfig">刷新</el-button>
              <router-link class="tb-link" to="/account-management">管理账号</router-link>
            </div>
          </div>

          <!-- 模式一：自动按表归属 + 双 FIFO 队列 -->
          <template v-if="dispatchMode === 'auto_fifo'">
            <p class="tb-hint">
              规则：表格已填「对接销售」→ 强行提队首、完成后移队尾；未填 → <strong>软广</strong>走个人 FIFO 队列、<strong>硬广</strong>走企业 FIFO 队列，并按<strong>「小红书可发 / 禁小红书」双内容池</strong>为每人均衡轮转取稿（含外站词自动屏蔽小红书）。
            </p>

            <div class="tb-fifo-panel">
              <div class="tb-fifo-box">
                <div class="tb-fifo-title">
                  <el-tag size="small" type="success">软广 → 个人 FIFO 队列</el-tag>
                  <span>{{ fifoQueues.personal.length }} 人</span>
                </div>
                <div v-if="fifoQueues.personal.length" class="tb-fifo-items">
                  <el-tag
                    v-for="(o, idx) in fifoQueues.personal"
                    :key="o.id"
                    size="small"
                    :type="o.valid_count > 0 ? '' : 'info'"
                    effect="plain"
                  >
                    {{ idx + 1 }}. {{ o.name }} ({{ o.valid_count }}有效<template v-if="o.excluded_count"> / {{ o.excluded_count }}跳过</template>)
                  </el-tag>
                </div>
                <div v-else class="tb-no-acc">暂无个人归属人，请先在账号管理创建</div>
              </div>

              <div class="tb-fifo-box">
                <div class="tb-fifo-title">
                  <el-tag size="small" type="warning">硬广 → 企业 FIFO 队列</el-tag>
                  <span>{{ fifoQueues.enterprise.length }} 人</span>
                </div>
                <div v-if="fifoQueues.enterprise.length" class="tb-fifo-items">
                  <el-tag
                    v-for="(o, idx) in fifoQueues.enterprise"
                    :key="o.id"
                    size="small"
                    :type="o.valid_count > 0 ? 'warning' : 'info'"
                    effect="plain"
                  >
                    {{ idx + 1 }}. {{ o.name }} ({{ o.valid_count }}有效<template v-if="o.excluded_count"> / {{ o.excluded_count }}跳过</template>)
                  </el-tag>
                </div>
                <div v-else class="tb-no-acc">暂无企业归属人，硬广行将被跳过</div>
              </div>
            </div>

            <!-- 按人员精细勾选参与发布的账号（跳过指定人的指定账号，自动 FIFO 与连续托管同步生效） -->
            <div v-if="ownersWithAccounts.length" class="tb-excl-panel">
              <div class="tb-excl-head">
                <span class="tb-excl-title">
                  按人筛选参与账号
                  <el-tag v-if="excludedAccountIds.length" size="small" type="warning" effect="light">
                    已跳过 {{ excludedAccountIds.length }} 个账号
                  </el-tag>
                  <span v-else class="tb-muted">（全部有效账号均参与）</span>
                </span>
                <div class="tb-bar-right">
                  <el-button
                    v-if="excludedAccountIds.length"
                    link
                    type="warning"
                    size="small"
                    :loading="updatingExcluded"
                    @click="handleClearAllExcludedAccounts"
                  >
                    全部恢复
                  </el-button>
                  <el-button
                    link
                    type="primary"
                    size="small"
                    @click="ownerAccountFilterOpen = !ownerAccountFilterOpen"
                  >
                    {{ ownerAccountFilterOpen ? '收起' : '展开选择要跳过的账号' }}
                  </el-button>
                </div>
              </div>

              <div v-if="ownerAccountFilterOpen" class="tb-excl-list">
                <div v-for="entry in ownersWithAccounts" :key="entry.owner.id" class="tb-excl-owner-row">
                  <div class="tb-excl-owner-head">
                    <el-tag
                      size="small"
                      :type="entry.owner.owner_type === 'enterprise' ? 'warning' : 'success'"
                      effect="light"
                    >
                      {{ entry.owner.owner_type === 'enterprise' ? '企' : '个' }}·{{ entry.owner.name }}
                    </el-tag>
                    <el-button
                      v-if="entry.validIds.length"
                      link
                      type="primary"
                      size="small"
                      :disabled="updatingExcluded"
                      @click="handleToggleOwnerAccounts(entry, !entry.allExcluded)"
                    >
                      {{ entry.allExcluded ? '恢复此人全部' : '跳过此人全部' }}
                    </el-button>
                  </div>
                  <div class="tb-excl-chips">
                    <el-checkbox
                      v-for="acc in entry.accounts"
                      :key="acc.id"
                      :model-value="acc.valid && !acc.excluded"
                      :disabled="!acc.valid || updatingExcluded"
                      border
                      size="small"
                      :class="{ 'is-excluded': acc.valid && acc.excluded }"
                      @change="(checked) => handleToggleExcludeAccount(acc.id, !checked)"
                    >
                      {{ acc.platform_name }} · {{ acc.name }}
                      <span v-if="!acc.valid" class="tb-expired">(失效)</span>
                      <span v-else-if="acc.excluded" class="tb-excl-tag">(跳过)</span>
                    </el-checkbox>
                    <span v-if="!entry.accounts.length" class="tb-muted">暂未绑定账号</span>
                  </div>
                </div>
              </div>
            </div>

            <div class="tb-platform-list tb-platform-grid">
              <div
                v-for="plat in platforms"
                :key="plat.key"
                class="tb-platform-item"
                :class="{ active: selectedPlatforms.includes(plat.key) }"
              >
                <div class="tb-platform-head" style="margin-bottom: 0">
                  <el-checkbox
                    :model-value="selectedPlatforms.includes(plat.key)"
                    @change="(checked) => togglePlatformOnly(plat.key, checked)"
                  >
                    <span class="tb-plat-name">
                      <img v-if="platformLogos[plat.key]" :src="platformLogos[plat.key]" alt="" class="tb-plat-logo" />
                      <strong>{{ plat.name }}</strong>
                      <el-tag size="small" effect="plain">{{ plat.mode === 'image' ? '图集' : '文章' }}</el-tag>
                      <el-tag v-if="plat.supports_list_works === false" size="small" type="info" effect="plain">无抓链</el-tag>
                    </span>
                  </el-checkbox>
                  <span class="tb-acc-stat">
                    {{ boundValidCountOf(plat.key) }} 有效
                  </span>
                </div>
              </div>
            </div>
          </template>

          <!-- 模式二：手动选人 / 账号（保留原有功能便于单人测试） -->
          <template v-else>
            <p class="tb-hint">可先按人员筛选，勾选平台后将自动选中当前人员在该平台下所有「已登录有效」的账号（也可逐个微调）。</p>

            <!-- 按人员筛选联动栏 -->
            <div class="tb-owner-filter" v-if="owners.length || unboundCount > 0">
              <span class="tb-owner-filter-label">按人员筛选：</span>
              <el-select
                v-model="selectedOwnerFilter"
                size="small"
                style="width: 260px"
                @change="onOwnerFilterChange"
              >
                <el-option label="全部人员" value="all" />
                <el-option
                  v-for="o in owners"
                  :key="o.id"
                  :label="`[${o.owner_type === 'enterprise' ? '企业' : '个人'}] ${o.name}（有效 ${o.valid_count} / 共 ${o.account_count}）`"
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
                      >[{{ acc.owner_type === 'enterprise' ? '企' : '个' }}·{{ acc.owner_name }}]</span>
                      <span v-if="!acc.valid" class="tb-expired">(失效)</span>
                    </el-checkbox>
                  </el-checkbox-group>
                </div>
                <div v-else class="tb-no-acc">
                  {{ selectedOwnerFilter === 'all' ? '暂无已添加账号' : '当前筛选人员在此平台暂无账号' }}
                </div>
              </div>
            </div>
          </template>
        </section>

        <section class="tb-card">
          <div class="tb-bar">
            <h2>3. 发布策略与参数</h2>
          </div>

          <el-form label-width="115px" size="default" class="tb-form">
            <el-form-item v-if="dispatchMode === 'manual'" label="账号分配策略">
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
                active-text="演练 / 存草稿（不推进正式队列）"
                inactive-text="正式发布"
              />
            </el-form-item>

            <el-form-item label="任务间隔(秒)">
              <el-input-number v-model="intervalSeconds" :min="0" :max="300" :step="1" />
              <span class="tb-inline-tip">串行执行，避免多浏览器并发风控</span>
            </el-form-item>

            <el-form-item label="补发与回写">
              <el-checkbox v-model="onlyUnpublishedRows">仅发布完全未发布的行（跳过已发/部分已发旧行）</el-checkbox>
              <el-checkbox v-model="skipPublished">仅补发未发布平台（跳过已发平台）</el-checkbox>
              <el-checkbox v-model="autoWriteback" :disabled="dryRun">
                自动回写对接销售 / 发布日期 / 账号，并后台自动补写发布链接
              </el-checkbox>
            </el-form-item>
          </el-form>

          <div class="tb-summary-box">
            <div class="tb-summary-nums">
              <div><strong>{{ selectedRows.length }}</strong><span>已选内容行</span></div>
              <div><strong>{{ selectedPlatforms.length }}</strong><span>已选平台</span></div>
              <div>
                <strong>{{ dispatchMode === 'auto_fifo' ? (fifoQueues.personal.length + fifoQueues.enterprise.length) : selectedAccountIds.length }}</strong>
                <span>{{ dispatchMode === 'auto_fifo' ? '队列人员数' : '已选账号' }}</span>
              </div>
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
            <el-button size="small" type="primary" plain @click="selectUnpublishedRows">仅选完全未发布行</el-button>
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
          <el-table-column label="编号" prop="code" width="95" />
          <el-table-column label="分类 / 对接销售" width="135">
            <template #default="{ row }">
              <div class="tb-cat-sales">
                <el-tag
                  v-if="row.content_category"
                  size="small"
                  :type="row.content_category.includes('硬广') ? 'warning' : 'success'"
                  effect="light"
                >
                  {{ row.content_category }}
                </el-tag>
                <el-tag v-else size="small" type="info" effect="plain">未分类</el-tag>
                <span v-if="row.sales_owner" class="tb-sales-name">{{ row.sales_owner }}</span>
                <span v-else class="tb-muted">待FIFO分配</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="小红书队列" width="128">
            <template #default="{ row }">
              <div class="tb-cat-sales">
                <el-tag
                  size="small"
                  :type="row.xhs_allowed === false ? 'danger' : 'success'"
                  effect="plain"
                >
                  {{ row.xhs_allowed === false ? '禁小红书' : '可发小红书' }}
                </el-tag>
                <el-tooltip
                  v-if="row.xhs_allowed === false && row.xhs_block_keywords?.length"
                  :content="`命中屏蔽词：${row.xhs_block_keywords.join('、')}`"
                  placement="top"
                >
                  <span class="tb-xhs-hit">
                    {{ row.xhs_block_keywords.slice(0, 2).join('、') }}{{ row.xhs_block_keywords.length > 2 ? '…' : '' }}
                  </span>
                </el-tooltip>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="封面标题" prop="title" min-width="170" show-overflow-tooltip />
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
          <el-table-column label="已发布状态" min-width="180">
            <template #default="{ row }">
              <div class="tb-status-tags">
                <el-tag
                  v-if="row.claim_info && row.claim_info.status === 'claimed'"
                  size="small"
                  type="warning"
                  effect="dark"
                >
                  {{ row.claim_info.worker_id || row.claim_info.owner_name }} 发布中
                </el-tag>
                <template v-for="p in displayStatusPlatforms(row)" :key="p.key">
                  <el-tooltip
                    v-if="isXhsBlockedWriteback(row, p.key)"
                    :content="row.sheet_published?.xiaohongshu?.url || '高风险禁止发送小红书'"
                    placement="top"
                  >
                    <el-tag size="small" type="danger" effect="plain">
                      {{ p.name }}: 高风险禁发
                    </el-tag>
                  </el-tooltip>
                  <el-tag
                    v-else
                    size="small"
                    :type="hasPublished(row, p.key) ? 'success' : 'info'"
                    effect="plain"
                  >
                    {{ p.name }}: {{ hasPublished(row, p.key) ? '已发' : '未发' }}
                  </el-tag>
                </template>
              </div>
            </template>
          </el-table-column>
        </el-table>
        <el-empty
          v-else
          :description="loadingSheet ? '正在自动拉取腾讯文档内容...' : '请先点击上方「拉取表格内容」读取腾讯文档数据'"
        />
      </section>

      <!-- 分配预览弹窗 -->
      <el-dialog v-model="previewVisible" title="待执行任务分配预览" width="880px">
        <div v-if="previewResult">
          <el-alert
            type="info"
            :closable="false"
            :title="`模式：${previewModeLabel(previewResult)} ｜ 涉及 ${previewResult.row_count} 行 ｜ 共 ${previewResult.task_count} 条发布任务 ｜ 跳过 ${previewResult.skipped_count} 条`"
            style="margin-bottom: 12px"
          />
          <el-table :data="previewResult.items" max-height="360" size="small" border>
            <el-table-column label="编号" prop="row_code" width="90" />
            <el-table-column label="分类" width="68">
              <template #default="{ row }">
                <el-tag v-if="row.content_category" size="small" :type="row.content_category.includes('硬广') ? 'warning' : 'success'" effect="plain">
                  {{ row.content_category }}
                </el-tag>
                <span v-else class="tb-muted">-</span>
              </template>
            </el-table-column>
            <el-table-column label="小红书池" width="84">
              <template #default="{ row }">
                <el-tag size="small" :type="row.xhs_allowed === false ? 'danger' : 'success'" effect="plain">
                  {{ row.xhs_allowed === false ? '禁小红书' : '可发' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="对接销售 / 来源" width="150" show-overflow-tooltip>
              <template #default="{ row }">
                <strong>{{ row.owner_name || '未绑定' }}</strong>
                <div class="tb-muted" style="font-size: 11px">{{ assignSourceLabel(row.assign_source) }}</div>
              </template>
            </el-table-column>
            <el-table-column label="平台" prop="platform_name" width="76" />
            <el-table-column label="发布账号" prop="account_name" width="135" show-overflow-tooltip />
            <el-table-column label="标题" prop="title" min-width="165" show-overflow-tooltip />
            <el-table-column label="配图" prop="image_count" width="58" />
          </el-table>

          <details v-if="previewResult.skipped && previewResult.skipped.length" class="tb-skipped-box">
            <summary>已跳过项详情（{{ previewResult.skipped.length }} 条）</summary>
            <ul>
              <li v-for="(s, idx) in previewResult.skipped" :key="idx">
                <strong>{{ s.row_code }}</strong>
                <span v-if="s.platform"> [{{ s.platform }}]</span>：{{ s.reason }}
              </li>
            </ul>
          </details>
        </div>
        <template #footer>
          <el-button @click="previewVisible = false">关闭</el-button>
          <el-button type="primary" :loading="starting" @click="confirmAndStart">确认并开始执行</el-button>
        </template>
      </el-dialog>
    </template>

    <!-- ========== Tab 2: 运行记录 & 回写 ========== -->
    <template v-else-if="activeTab === 'runs'">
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
          <el-table-column
            v-if="nodeInfo.db_mode === 'postgres'"
            label="执行设备"
            prop="worker_id"
            width="145"
            show-overflow-tooltip
          />
          <el-table-column label="人员名称" prop="owner_names" width="130" show-overflow-tooltip>
            <template #default="{ row }">
              <span v-if="row.owner_names">{{ row.owner_names }}</span>
              <span v-else class="tb-muted">-</span>
            </template>
          </el-table-column>
          <el-table-column label="文档" prop="sheet_title" min-width="150" show-overflow-tooltip />
          <el-table-column label="策略 / 模式" width="165">
            <template #default="{ row }">
              {{ row.strategy === 'autopilot' ? '连续托管' : (row.strategy === 'auto_fifo' ? '自动FIFO' : (row.strategy === 'broadcast' ? '全量广播' : '轮询')) }} ·
              <el-tag size="small" :type="row.dry_run ? 'warning' : 'success'">
                {{ row.dry_run ? '演练' : '正式' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="进度" width="205">
            <template #default="{ row }">
              成功 {{ row.success_count }} / 失败 {{ row.failed_count }}<template v-if="row.skipped_count > 0"> / 取消 {{ row.skipped_count }}</template> / 共 {{ row.total_tasks }}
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
              v-if="!['queued', 'running'].includes(currentRun.status) && hasRetryableTasks"
              size="small"
              type="warning"
              @click="handleRetryRun"
            >
              {{ retryRunButtonText }}
            </el-button>
            <el-button
              size="small"
              type="success"
              plain
              :loading="writebackLoading"
              :disabled="nodeInfo.db_mode === 'postgres' && !nodeInfo.is_writeback_master && !nodeInfo.writeback_master_node"
              @click="handleWriteback(true)"
            >
              {{
                nodeInfo.db_mode === 'postgres' && !nodeInfo.is_writeback_master
                  ? (nodeInfo.writeback_master_node ? '提交主节点补写' : '未指定回写主节点')
                  : '立即手动补写（兜底）'
              }}
            </el-button>
            <el-button size="small" @click="selectRun(currentRun.id)">刷新详情</el-button>
          </div>
        </div>
        <p class="tb-hint" style="margin-top: -6px">
          <template v-if="nodeInfo.db_mode === 'postgres' && !nodeInfo.is_writeback_master">
            多机模式下本机发布后会自动把记录与抓取到的作品链接写入共享数据库，由回写主节点
            <strong>{{ nodeInfo.writeback_master_node || '（尚未指定）' }}</strong>
            每 90 秒统一回填腾讯文档；点击「提交主节点补写」可将本批次重新加入主节点回写队列（不会在本机打开腾讯文档）。
          </template>
          <template v-else>
            正式发布结束后系统会<strong>自动回写</strong>对接销售、发布日期与平台账号（高风险禁发小红书的行也会自动回填小红书账号与禁发原因），并在平台抓回作品链接后由后台每 90 秒<strong>自动补写</strong>链接，通常无需手动点击。
          </template>
        </p>

        <el-progress
          :percentage="runProgress"
          :status="currentRun.status === 'done' ? 'success' : (currentRun.status === 'failed' ? 'exception' : undefined)"
          style="margin-bottom: 14px"
        />

        <el-table :data="currentTasks" max-height="460" size="small" border>
          <el-table-column label="编号" prop="row_code" width="90" />
          <el-table-column label="对接销售" prop="owner_name" width="95" show-overflow-tooltip />
          <el-table-column label="平台" prop="platform_name" width="76" />
          <el-table-column label="账号" prop="account_name" width="125" show-overflow-tooltip />
          <el-table-column label="标题" prop="title" min-width="160" show-overflow-tooltip />
          <el-table-column label="发布状态" width="100">
            <template #default="{ row }">
              <el-tag size="small" :type="taskStatusTag(row.status)">
                {{ taskStatusLabel(row.status, Boolean(currentRun?.dry_run)) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="发布链接" min-width="180" show-overflow-tooltip>
            <template #default="{ row }">
              <a v-if="row.publish_url" :href="row.publish_url" target="_blank" class="tb-link">{{ row.publish_url }}</a>
              <span v-else class="tb-muted">
                {{ row.status === 'success' ? (currentRun?.dry_run ? '演练未发布' : '待异步同步抓链') : '-' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="腾讯回写" width="110">
            <template #default="{ row }">
              <el-tag size="small" :type="wbTag(row.writeback_status)">{{ wbLabel(row.writeback_status) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="备注 / 错误信息" min-width="200" show-overflow-tooltip>
            <template #default="{ row }">
              <span :class="row.status === 'failed' || row.writeback_status === 'failed' ? 'tb-err' : 'tb-muted'">
                {{ row.error_message || row.writeback_error || '' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="88" fixed="right" align="center">
            <template #default="{ row }">
              <el-button
                v-if="row.status === 'failed' || row.status === 'cancelled'"
                size="small"
                type="warning"
                plain
                :loading="retryingTaskId === row.id"
                :disabled="['queued', 'running'].includes(currentRun.status) || Boolean(retryingTaskId)"
                @click="handleRetryTask(row)"
              >
                {{ row.status === 'cancelled' ? '恢复' : '重试' }}
              </el-button>
              <span v-else class="tb-muted">-</span>
            </template>
          </el-table-column>
        </el-table>
      </section>
    </template>

    <!-- ========== Tab 3: 失败任务列表（按单日筛选） ========== -->
    <template v-else>
      <section class="tb-card">
        <div class="tb-bar">
          <h2>
            失败任务列表
            <el-tag size="small" :type="failedTasks.length ? 'danger' : 'success'" style="margin-left: 8px">
              {{ failedDate }} · 共 {{ failedTasks.length }} 条
            </el-tag>
          </h2>
          <div class="tb-bar-right">
            <el-date-picker
              v-model="failedDate"
              type="date"
              value-format="YYYY-MM-DD"
              :clearable="false"
              placeholder="选择日期"
              size="small"
              style="width: 145px"
              @change="loadFailedTasks"
            />
            <el-button
              size="small"
              type="warning"
              :loading="retryingAllFailed"
              :disabled="!failedTasks.length || failedHasActiveRun || Boolean(retryingFailedTaskId)"
              @click="handleRetryAllFailed"
            >
              一键重试（{{ failedTasks.length }}）
            </el-button>
            <el-button size="small" :loading="failedLoading" @click="loadFailedTasks">刷新</el-button>
          </div>
        </div>

        <el-alert
          v-if="failedHasActiveRun"
          type="info"
          :closable="false"
          show-icon
          title="当前本机有批次任务正在执行中，列表每 3 秒自动刷新，执行完成后可继续重试。"
          style="margin-bottom: 12px"
        />

        <el-table
          :data="failedTasks"
          v-loading="failedLoading"
          max-height="560"
          size="small"
          border
          :empty-text="`${failedDate} 暂无失败任务`"
        >
          <el-table-column label="失败时间" width="160">
            <template #default="{ row }">{{ formatTime(row.failed_at || row.finished_at || row.created_at) }}</template>
          </el-table-column>
          <el-table-column
            v-if="nodeInfo.db_mode === 'postgres'"
            label="执行设备"
            prop="worker_id"
            width="140"
            show-overflow-tooltip
          />
          <el-table-column label="人员名称" prop="owner_name" width="95" show-overflow-tooltip>
            <template #default="{ row }">
              <span v-if="row.owner_name">{{ row.owner_name }}</span>
              <span v-else class="tb-muted">-</span>
            </template>
          </el-table-column>
          <el-table-column label="编号" prop="row_code" width="90" />
          <el-table-column label="平台" prop="platform_name" width="76" />
          <el-table-column label="账号" prop="account_name" width="125" show-overflow-tooltip />
          <el-table-column label="标题" prop="title" min-width="150" show-overflow-tooltip />
          <el-table-column label="失败原因" min-width="220" show-overflow-tooltip>
            <template #default="{ row }">
              <span class="tb-err">{{ row.error_message || '未知错误' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="136" fixed="right" align="center">
            <template #default="{ row }">
              <el-button
                size="small"
                type="warning"
                plain
                :loading="retryingFailedTaskId === row.id"
                :disabled="failedHasActiveRun || retryingAllFailed || Boolean(retryingFailedTaskId)"
                @click="handleRetrySingleFailed(row)"
              >
                重试
              </el-button>
              <el-button
                size="small"
                link
                type="primary"
                @click="jumpToRun(row.run_id)"
              >
                批次
              </el-button>
            </template>
          </el-table-column>
        </el-table>
      </section>
    </template>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onUnmounted, nextTick } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { tencentBatchApi } from '@/api/tencentBatch'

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

const activeTab = ref('plan')
const sheetUrl = ref('')
const sheetMeta = ref(null)
const sheetRows = ref([])
const skippedEmpty = ref(0)
const xhsPoolSummary = ref(null)
const xhsKeywordsList = ref([])
const xhsKeywordsText = ref('')
const xhsKeywordsEditorOpen = ref(false)
const xhsKeywordsSaving = ref(false)
const selectedRows = ref([])
const rowsTableRef = ref(null)

const platforms = ref([])
const accountsByPlatform = ref({})
const excludedAccountIds = ref([])
const ownerAccountFilterOpen = ref(false)
const updatingExcluded = ref(false)
const owners = ref([])
const unboundCount = ref(0)
const fifoQueues = ref({ personal: [], enterprise: [] })
const autoWritebackDaemon = ref({ enabled: true, paused_auth: false, last_message: '' })
const nodeInfo = ref({
  db_mode: 'sqlite',
  node_id: '',
  workspace_user: '',
  worker_id: '',
  is_writeback_master: true,
  writeback_master_node: ''
})
const wbMasterLoading = ref(false)
// 'auto_fifo' (默认自动归属+双FIFO队列) | 'manual' (手动选人/选号)
const dispatchMode = ref('auto_fifo')
// 'all' | 'unbound' | number(ownerId)
const selectedOwnerFilter = ref('all')
const selectedPlatforms = ref([])
const selectedAccountIds = ref([])

// 默认策略 B（全量广播）、正文段落穿插配图、正式发布、仅发布完全未发布行 & 仅补未发布平台默认开启
const strategy = ref('broadcast')
const htmlLayout = ref('interleave')
const dryRun = ref(false)
const intervalSeconds = ref(5)
const onlyUnpublishedRows = ref(true)
const skipPublished = ref(true)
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
const retryingTaskId = ref('')
let pollTimer = null

// 失败任务列表（按单日筛选）
function getTodayDateStr() {
  const d = new Date()
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}
const failedDate = ref(getTodayDateStr())
const failedTasks = ref([])
const failedLoading = ref(false)
const failedHasActiveRun = ref(false)
const retryingFailedTaskId = ref('')
const retryingAllFailed = ref(false)
let failedPollTimer = null

// 连续自动托管状态
const autopilotLoading = ref(false)
const autopilotConfig = ref({
  schedule_mode: 'time_windows',
  time_windows: [
    { start: '06:00', end: '10:00' },
    { start: '14:00', end: '16:00' }
  ],
  fallback_windows: [{ start: '10:00', end: '12:00' }],
  min_slot_gap_min: 3,
  quota_mode: 'ramp',
  daily_limit: 2,
  same_owner_interval_min: 1,
  same_owner_jitter_min: 1,
  between_owners_interval_min: 5,
  between_owners_jitter_min: 3,
  same_account_min_interval_min: 60,
  idle_poll_interval_min: 10,
  only_unpublished_rows: true,
  dry_run: false
})
const autopilotState = ref({
  running: false,
  phase: 'stopped',
  next_run_at: '',
  last_run_id: '',
  message: '已停止（重启软件后默认停止，点击「开启连续自动托管」后启动）'
})
const todayQuota = ref([])
const dailySchedule = ref(null)
let autopilotTimer = null

const autopilotPhaseLabel = computed(() => {
  return (
    {
      stopped: '已停止',
      idle: '巡检中',
      waiting_slot: '等待定时槽',
      waiting_tomorrow: '等待次日时段',
      account_cooldown: '同账号冷却中',
      running_round: '正在发布本轮',
      cooling: '不同人冷却中',
      quota_full: '今日配额已满',
      no_content: '暂无待发图文',
      waiting_manual: '等待手动任务',
      error: '异常待重试'
    }[autopilotState.value.phase] || autopilotState.value.phase
  )
})

const autopilotTagType = computed(() => {
  if (!autopilotState.value.running) return 'info'
  if (autopilotState.value.phase === 'running_round') return 'primary'
  if (autopilotState.value.phase === 'error') return 'danger'
  if (['quota_full', 'account_cooldown', 'waiting_tomorrow'].includes(autopilotState.value.phase)) {
    return 'warning'
  }
  return 'success'
})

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

function boundValidCountOf(pkey) {
  const list = accountsByPlatform.value[pkey] || []
  return list.filter((a) => a.valid && !a.excluded && a.owner_id != null).length
}

const ownersWithAccounts = computed(() => {
  const allAccs = []
  for (const p of platforms.value) {
    for (const acc of accountsByPlatform.value[p.key] || []) {
      allAccs.push(acc)
    }
  }
  return owners.value.map((o) => {
    const accs = allAccs.filter((a) => a.owner_id === o.id)
    const validIds = accs.filter((a) => a.valid).map((a) => a.id)
    const allExcluded = validIds.length > 0 && validIds.every((id) => excludedAccountIds.value.includes(id))
    return { owner: o, accounts: accs, validIds, allExcluded }
  })
})

function applyExcludedResponse(data) {
  if (!data) return
  if (Array.isArray(data.excluded_account_ids)) {
    excludedAccountIds.value = data.excluded_account_ids
  }
  if (data.accounts_by_platform) {
    accountsByPlatform.value = data.accounts_by_platform
  }
  if (Array.isArray(data.owners)) {
    owners.value = data.owners
  }
  if (typeof data.unbound_count === 'number') {
    unboundCount.value = data.unbound_count
  }
  if (data.fifo_queues) {
    fifoQueues.value = data.fifo_queues
  }
  if (Array.isArray(data.today_quota)) {
    todayQuota.value = data.today_quota
  }
  if (data.daily_schedule) {
    dailySchedule.value = data.daily_schedule
  }
}

async function handleToggleExcludeAccount(accountId, excluded) {
  updatingExcluded.value = true
  try {
    const res = await tencentBatchApi.updateExcludedAccounts({
      account_id: accountId,
      excluded: Boolean(excluded)
    })
    applyExcludedResponse(res.data)
    ElMessage.success(res.msg || (excluded ? '已跳过该账号' : '已恢复该账号'))
  } finally {
    updatingExcluded.value = false
  }
}

async function handleToggleOwnerAccounts(entry, excludeAll) {
  if (!entry.validIds.length) return
  updatingExcluded.value = true
  try {
    const res = await tencentBatchApi.updateExcludedAccounts({
      account_ids: entry.validIds,
      excluded: Boolean(excludeAll)
    })
    applyExcludedResponse(res.data)
    ElMessage.success(res.msg || (excludeAll ? `已跳过 ${entry.owner.name} 的全部账号` : `已恢复 ${entry.owner.name} 的全部账号`))
  } finally {
    updatingExcluded.value = false
  }
}

async function handleClearAllExcludedAccounts() {
  updatingExcluded.value = true
  try {
    const res = await tencentBatchApi.updateExcludedAccounts({
      excluded_account_ids: []
    })
    applyExcludedResponse(res.data)
    ElMessage.success('已恢复全部账号参与自动发布')
  } finally {
    updatingExcluded.value = false
  }
}

function togglePlatformOnly(pkey, checked) {
  if (checked) {
    if (!selectedPlatforms.value.includes(pkey)) {
      selectedPlatforms.value = [...selectedPlatforms.value, pkey]
    }
  } else {
    selectedPlatforms.value = selectedPlatforms.value.filter((k) => k !== pkey)
  }
}

function onDispatchModeChange(mode) {
  if (mode === 'manual' && selectedAccountIds.value.length === 0) {
    onOwnerFilterChange()
  }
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
  if (dispatchMode.value === 'auto_fifo') {
    let total = 0
    for (const row of selectedRows.value) {
      if (onlyUnpublishedRows.value && hasAnyPublished(row)) continue
      for (const pkey of selectedPlatforms.value) {
        if (pkey === 'xiaohongshu' && row.xhs_allowed === false) continue
        if (skipPublished.value && hasPublished(row, pkey)) continue
        total += 1
      }
    }
    return total
  }
  let total = 0
  for (const row of selectedRows.value) {
    if (onlyUnpublishedRows.value && hasAnyPublished(row)) continue
    for (const pkey of selectedPlatforms.value) {
      if (pkey === 'xiaohongshu' && row.xhs_allowed === false) continue
      const chosenAccs = accountsOf(pkey).filter((a) => selectedAccountIds.value.includes(a.id))
      if (!chosenAccs.length) continue
      total += strategy.value === 'round_robin' ? 1 : chosenAccs.length
    }
  }
  return total
})

const canRun = computed(() => {
  if (!sheetUrl.value.trim() || !selectedRows.value.length || !selectedPlatforms.value.length) {
    return false
  }
  if (dispatchMode.value === 'auto_fifo') {
    return owners.value.some((o) => o.valid_count > 0)
  }
  return selectedAccountIds.value.length > 0
})

function isXhsBlockedWriteback(row, pkey) {
  if (pkey !== 'xiaohongshu') return false
  const urlVal = String(row.sheet_published?.xiaohongshu?.url || '').trim()
  if (!urlVal || /^https?:\/\//i.test(urlVal)) return false
  return urlVal.includes('禁止发送小红书') || urlVal.includes('禁发') || urlVal.includes('高风险')
}

function hasPublished(row, pkey) {
  const sheetUrlVal = row.sheet_published?.[pkey]?.url
  const localArr = row.local_published?.[pkey] || []
  return Boolean(sheetUrlVal) || localArr.length > 0
}

function hasAnyPublished(row) {
  const sp = row.sheet_published || {}
  for (const k of Object.keys(sp)) {
    if (sp[k]?.url) return true
  }
  const lp = row.local_published || {}
  for (const k of Object.keys(lp)) {
    if (Array.isArray(lp[k]) && lp[k].length > 0) return true
  }
  return false
}

function displayStatusPlatforms(row) {
  const chosen = new Set(selectedPlatforms.value)
  const list = platforms.value.filter((p) => chosen.has(p.key) || hasPublished(row, p.key))
  return list.length ? list : platforms.value.slice(0, 4)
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

async function selectUnpublishedRows() {
  if (!rowsTableRef.value) return
  rowsTableRef.value.clearSelection()
  await nextTick()
  sheetRows.value.forEach((row) => {
    if (!hasAnyPublished(row)) {
      rowsTableRef.value.toggleRowSelection(row, true)
    }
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
  excludedAccountIds.value = Array.isArray(data.excluded_account_ids) ? data.excluded_account_ids : []
  owners.value = data.owners || []
  unboundCount.value = data.unbound_count || 0
  fifoQueues.value = data.fifo_queues || { personal: [], enterprise: [] }
  if (Array.isArray(data.xhs_block_keywords)) {
    xhsKeywordsList.value = data.xhs_block_keywords
    xhsKeywordsText.value = data.xhs_block_keywords.join('、')
  }
  if (data.node_info) {
    nodeInfo.value = data.node_info
  }
  autoWritebackDaemon.value = data.auto_writeback_daemon || { enabled: true, paused_auth: false, last_message: '' }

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

async function handleLoadSheet(opts = {}) {
  const silent = opts?.silent === true
  if (!sheetUrl.value.trim()) {
    if (!silent) {
      ElMessage.warning('请先输入腾讯文档链接')
    }
    return
  }
  loadingSheet.value = true
  try {
    const res = await tencentBatchApi.loadSheet(sheetUrl.value.trim())
    const data = res.data || {}
    sheetMeta.value = data.sheet || null
    sheetRows.value = data.rows || []
    skippedEmpty.value = data.skipped_empty || 0
    xhsPoolSummary.value = data.xhs_pool_summary || null
    if (Array.isArray(data.xhs_block_keywords)) {
      xhsKeywordsList.value = data.xhs_block_keywords
      xhsKeywordsText.value = data.xhs_block_keywords.join('、')
    }
    await nextTick()
    // 默认勾选全部有效行，方便直接开测（也可点「仅选第 1 条测试」）
    if (rowsTableRef.value) {
      selectAllRows()
    } else {
      selectedRows.value = [...sheetRows.value]
    }
    if (!silent) {
      ElMessage.success(`成功读取 ${sheetRows.value.length} 条有效图文内容`)
    }
  } catch {
    // 响应拦截器已统一提示错误，自动拉取失败不阻塞页面初始化
  } finally {
    loadingSheet.value = false
  }
}

watch(activeTab, async (tab) => {
  if (tab === 'plan' && sheetRows.value.length && selectedRows.value.length) {
    await nextTick()
    if (rowsTableRef.value) {
      const selectedCodes = new Set(selectedRows.value.map((r) => r.code))
      rowsTableRef.value.clearSelection()
      sheetRows.value.forEach((row) => {
        if (selectedCodes.has(row.code)) {
          rowsTableRef.value.toggleRowSelection(row, true)
        }
      })
    }
  }
})

function parseXhsKeywordsInput(text) {
  return String(text || '')
    .split(/[\n,，、;；\s]+/)
    .map((s) => s.trim())
    .filter(Boolean)
}

async function handleSaveXhsKeywords() {
  xhsKeywordsSaving.value = true
  try {
    const keywords = parseXhsKeywordsInput(xhsKeywordsText.value)
    const res = await tencentBatchApi.saveXhsKeywords({ keywords })
    const saved = res.data?.xhs_block_keywords || keywords
    xhsKeywordsList.value = saved
    xhsKeywordsText.value = saved.join('、')
    ElMessage.success(res.msg || '已保存小红书屏蔽词')
    if (sheetUrl.value.trim()) {
      await handleLoadSheet({ silent: true })
    }
  } finally {
    xhsKeywordsSaving.value = false
  }
}

async function handleResetXhsKeywords() {
  xhsKeywordsSaving.value = true
  try {
    const res = await tencentBatchApi.saveXhsKeywords({ reset: true })
    const saved = res.data?.xhs_block_keywords || []
    xhsKeywordsList.value = saved
    xhsKeywordsText.value = saved.join('、')
    ElMessage.success(res.msg || '已恢复默认小红书屏蔽词')
    if (sheetUrl.value.trim()) {
      await handleLoadSheet({ silent: true })
    }
  } finally {
    xhsKeywordsSaving.value = false
  }
}

function buildPayload() {
  return {
    sheet_url: sheetUrl.value.trim(),
    sheet_title: sheetMeta.value?.title || '',
    rows: selectedRows.value,
    platforms: selectedPlatforms.value,
    account_ids: dispatchMode.value === 'manual' ? selectedAccountIds.value : [],
    dispatch_mode: dispatchMode.value,
    strategy: strategy.value,
    html_layout: htmlLayout.value,
    dry_run: dryRun.value,
    auto_writeback: autoWriteback.value,
    interval_seconds: intervalSeconds.value,
    only_unpublished_rows: onlyUnpublishedRows.value,
    skip_published: skipPublished.value
  }
}

function previewModeLabel(res) {
  if (res.dispatch_mode === 'auto_fifo' || res.strategy === 'auto_fifo') {
    return '自动归属 + 双 FIFO 队列'
  }
  return res.strategy === 'broadcast' ? '手动 · 策略 B 全量广播' : '手动 · 策略 A 轮询均分'
}

function assignSourceLabel(src) {
  return (
    {
      sheet_owner: '表格指定(提队首→移队尾)',
      fifo_personal: '软广·个人FIFO队列',
      fifo_enterprise: '硬广·企业FIFO队列',
      manual: '手动选择'
    }[src] || src || ''
  )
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

async function handleToggleWritebackMaster(enable) {
  wbMasterLoading.value = true
  try {
    const res = await tencentBatchApi.setWritebackMaster(enable)
    if (res.data) {
      nodeInfo.value = res.data
    }
    ElMessage.success(res.msg || (enable ? '已设本机为回写主节点' : '已取消本机回写主节点'))
    await loadAutopilotStatus(false)
  } finally {
    wbMasterLoading.value = false
  }
}

async function loadRuns() {
  const res = await tencentBatchApi.listRuns()
  runs.value = res.data || []
  const validIds = new Set(runs.value.map((r) => r.id))
  if (currentRun.value && !validIds.has(currentRun.value.id)) {
    currentRun.value = null
    currentTasks.value = []
    stopPolling()
  }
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
          loadAutopilotStatus(false).catch(() => {})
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

async function loadFailedTasks(silent = false) {
  if (!failedDate.value) {
    failedDate.value = getTodayDateStr()
  }
  if (!silent) {
    failedLoading.value = true
  }
  try {
    const res = await tencentBatchApi.listFailedTasks(failedDate.value)
    failedTasks.value = res.data?.tasks || []
    failedHasActiveRun.value = Boolean(res.data?.has_active_local_run)
    scheduleFailedPolling()
  } finally {
    if (!silent) {
      failedLoading.value = false
    }
  }
}

function stopFailedPolling() {
  if (failedPollTimer) {
    clearInterval(failedPollTimer)
    failedPollTimer = null
  }
}

function scheduleFailedPolling() {
  stopFailedPolling()
  if (activeTab.value === 'failed' && failedHasActiveRun.value) {
    failedPollTimer = setInterval(async () => {
      if (activeTab.value !== 'failed') {
        stopFailedPolling()
        return
      }
      try {
        const res = await tencentBatchApi.listFailedTasks(failedDate.value)
        failedTasks.value = res.data?.tasks || []
        failedHasActiveRun.value = Boolean(res.data?.has_active_local_run)
        if (!failedHasActiveRun.value) {
          stopFailedPolling()
          loadAutopilotStatus(false).catch(() => {})
        }
      } catch {
        stopFailedPolling()
      }
    }, 3000)
  }
}

async function handleRetrySingleFailed(task) {
  if (!task?.run_id || !task?.id || retryingFailedTaskId.value || retryingAllFailed.value) return
  retryingFailedTaskId.value = task.id
  try {
    const res = await tencentBatchApi.retryTask(task.run_id, task.id)
    ElMessage.success(res.msg || '已重新入队该任务')
    await Promise.all([
      loadFailedTasks(true),
      loadAutopilotStatus(false).catch(() => {})
    ])
  } catch {
    // 错误提示已由请求拦截器统一处理
  } finally {
    retryingFailedTaskId.value = ''
  }
}

async function handleRetryAllFailed() {
  if (!failedTasks.value.length || retryingAllFailed.value || failedHasActiveRun.value) return
  try {
    await ElMessageBox.confirm(
      `确认一键重试 ${failedDate.value} 的全部 ${failedTasks.value.length} 条失败任务？系统将按原批次依次串行执行。`,
      '确认一键重试',
      { type: 'warning', confirmButtonText: '确认重试', cancelButtonText: '取消' }
    )
  } catch {
    return
  }
  retryingAllFailed.value = true
  try {
    const res = await tencentBatchApi.retryFailedTasksByDate(failedDate.value)
    ElMessage.success(res.msg || '已一键重新入队')
    await Promise.all([
      loadFailedTasks(true),
      loadAutopilotStatus(false).catch(() => {})
    ])
  } catch {
    // 错误提示已由请求拦截器统一处理
  } finally {
    retryingAllFailed.value = false
  }
}

const runProgress = computed(() => {
  if (!currentRun.value || !currentRun.value.total_tasks) return 0
  const done = (currentRun.value.success_count || 0) + (currentRun.value.failed_count || 0) + (currentRun.value.skipped_count || 0)
  return Math.min(100, Math.round((done / currentRun.value.total_tasks) * 100))
})

const failedTaskCount = computed(() =>
  currentTasks.value.filter(t => t.status === 'failed').length
)
const cancelledTaskCount = computed(() =>
  currentTasks.value.filter(t => t.status === 'cancelled').length
)
const hasRetryableTasks = computed(() =>
  failedTaskCount.value > 0 || cancelledTaskCount.value > 0
)
const retryRunButtonText = computed(() => {
  if (cancelledTaskCount.value > 0 && failedTaskCount.value > 0) return '恢复取消 / 重试失败任务'
  if (cancelledTaskCount.value > 0) return '恢复已取消任务'
  return '重试失败任务'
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
  await Promise.all([
    selectRun(currentRun.value.id),
    loadRuns(),
    loadAutopilotStatus(false).catch(() => {})
  ])
}

async function handleRetryTask(task) {
  if (!currentRun.value || !task?.id || retryingTaskId.value) return
  retryingTaskId.value = task.id
  try {
    const res = await tencentBatchApi.retryTask(currentRun.value.id, task.id)
    ElMessage.success(res.msg || '已重新入队该任务')
    await Promise.all([
      selectRun(currentRun.value.id),
      loadRuns(),
      loadAutopilotStatus(false).catch(() => {})
    ])
  } catch {
    // 错误提示已由请求拦截器统一处理
  } finally {
    retryingTaskId.value = ''
  }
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

function taskStatusLabel(s, isDryRun = false) {
  if (s === 'success' && isDryRun) return '演练通过'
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

function applyAutopilotPayload(d, applyConfig = false) {
  if (!d) return
  if (d.state) autopilotState.value = d.state
  if (d.today_quota) todayQuota.value = d.today_quota
  if (d.daily_schedule !== undefined) dailySchedule.value = d.daily_schedule
  if (d.node_info) nodeInfo.value = d.node_info
  if (d.auto_writeback_daemon) autoWritebackDaemon.value = d.auto_writeback_daemon
  if (applyConfig && d.config) {
    autopilotConfig.value = {
      schedule_mode: d.config.schedule_mode || 'time_windows',
      time_windows: Array.isArray(d.config.time_windows) && d.config.time_windows.length
        ? d.config.time_windows.map((w) => ({ start: w.start, end: w.end }))
        : [{ start: '06:00', end: '10:00' }],
      fallback_windows: Array.isArray(d.config.fallback_windows)
        ? d.config.fallback_windows.map((w) => ({ start: w.start, end: w.end }))
        : [],
      min_slot_gap_min: d.config.min_slot_gap_min ?? 3,
      quota_mode: d.config.quota_mode || 'ramp',
      daily_limit: d.config.daily_limit ?? 2,
      same_owner_interval_min: d.config.same_owner_interval_min ?? 1,
      same_owner_jitter_min: d.config.same_owner_jitter_min ?? 1,
      between_owners_interval_min: d.config.between_owners_interval_min ?? 5,
      between_owners_jitter_min: d.config.between_owners_jitter_min ?? 3,
      same_account_min_interval_min: d.config.same_account_min_interval_min ?? 60,
      idle_poll_interval_min: d.config.idle_poll_interval_min ?? 10,
      only_unpublished_rows: d.config.only_unpublished_rows !== false,
      dry_run: Boolean(d.config.dry_run)
    }
  }
}

function addTimeWindow(kind) {
  if (kind === 'fallback') {
    autopilotConfig.value.fallback_windows.push({ start: '10:00', end: '12:00' })
  } else {
    autopilotConfig.value.time_windows.push({ start: '14:00', end: '16:00' })
  }
}

function removeTimeWindow(kind, idx) {
  if (kind === 'fallback') {
    autopilotConfig.value.fallback_windows.splice(idx, 1)
  } else if (autopilotConfig.value.time_windows.length > 1) {
    autopilotConfig.value.time_windows.splice(idx, 1)
  }
}

function formatSlotClock(iso) {
  return iso ? String(iso).replace('T', ' ').slice(11, 19) : ''
}

function slotStatusShort(sl) {
  const winTag = sl.window_index !== undefined && sl.window_index !== null ? `时段${Number(sl.window_index) + 1}` : ''
  if (sl.status === 'done') {
    return sl.owner_name ? `${sl.owner_name}·${sl.row_code || '已发'}` : '已发'
  }
  if (sl.status === 'running') {
    return sl.owner_name ? `发中·${sl.owner_name}` : '发布中'
  }
  if (sl.status === 'skipped') {
    return sl.owner_name ? `跳过·${sl.owner_name}` : '跳过'
  }
  if (sl.owner_name) {
    return winTag ? `${winTag}·${sl.owner_name}` : sl.owner_name
  }
  return winTag ? `${winTag}·待发` : '待发'
}

async function loadAutopilotStatus(applyConfig = false) {
  try {
    const res = await tencentBatchApi.getAutopilotStatus()
    applyAutopilotPayload(res.data, applyConfig)
    scheduleAutopilotPolling()
  } catch {
    // 忽略静默轮询异常
  }
}

function scheduleAutopilotPolling() {
  if (autopilotTimer) {
    clearInterval(autopilotTimer)
    autopilotTimer = null
  }
  if (autopilotState.value.running) {
    autopilotTimer = setInterval(() => {
      loadAutopilotStatus(false)
    }, 5000)
  }
}

function buildAutopilotPayload() {
  return {
    sheet_url: sheetUrl.value.trim(),
    platforms: selectedPlatforms.value.length ? selectedPlatforms.value : platforms.value.map((p) => p.key),
    schedule_mode: autopilotConfig.value.schedule_mode,
    time_windows: autopilotConfig.value.time_windows,
    fallback_windows: autopilotConfig.value.fallback_windows,
    min_slot_gap_min: autopilotConfig.value.min_slot_gap_min,
    quota_mode: autopilotConfig.value.quota_mode,
    daily_limit: autopilotConfig.value.daily_limit,
    same_owner_interval_min: autopilotConfig.value.same_owner_interval_min,
    same_owner_jitter_min: autopilotConfig.value.same_owner_jitter_min,
    between_owners_interval_min: autopilotConfig.value.between_owners_interval_min,
    between_owners_jitter_min: autopilotConfig.value.between_owners_jitter_min,
    same_account_min_interval_min: autopilotConfig.value.same_account_min_interval_min,
    idle_poll_interval_min: autopilotConfig.value.idle_poll_interval_min,
    html_layout: htmlLayout.value,
    only_unpublished_rows: autopilotConfig.value.only_unpublished_rows,
    dry_run: autopilotConfig.value.dry_run,
    auto_writeback: true
  }
}

async function handleSaveAutopilotConfig() {
  autopilotLoading.value = true
  try {
    const res = await tencentBatchApi.saveAutopilotConfig(buildAutopilotPayload())
    applyAutopilotPayload(res.data, true)
    ElMessage.success(res.msg || '托管参数已保存')
  } finally {
    autopilotLoading.value = false
  }
}

async function handleRegenerateSchedule() {
  autopilotLoading.value = true
  try {
    const res = await tencentBatchApi.regenerateAutopilotSchedule()
    applyAutopilotPayload(res.data, false)
    ElMessage.success(res.msg || '已重新生成今日时间表')
  } finally {
    autopilotLoading.value = false
  }
}

async function handleStartAutopilot() {
  if (!sheetUrl.value.trim()) {
    ElMessage.warning('请先填写腾讯文档链接')
    return
  }
  if (!autopilotConfig.value.dry_run) {
    const quotaText = autopilotConfig.value.quota_mode === 'ramp'
      ? '6天阶梯随机(第1周1-3篇 / 第2周3-4篇 / 第3周+4-5篇)'
      : `每账号固定上限 ${autopilotConfig.value.daily_limit} 条/天`
    const winText = autopilotConfig.value.schedule_mode === 'time_windows'
      ? `主时段 ${autopilotConfig.value.time_windows.map((w) => `${w.start}-${w.end}`).join('、')}` +
        (autopilotConfig.value.fallback_windows.length
          ? `（备用 ${autopilotConfig.value.fallback_windows.map((w) => `${w.start}-${w.end}`).join('、')}）`
          : '')
      : `不同人间隔 ${autopilotConfig.value.between_owners_interval_min}+0~${autopilotConfig.value.between_owners_jitter_min} 分钟`
    try {
      await ElMessageBox.confirm(
        `将开启连续自动托管（正式发布）：${quotaText}；${winText}；同人多平台间隔 ${autopilotConfig.value.same_owner_interval_min}+0~${autopilotConfig.value.same_owner_jitter_min} 分钟，同账号发完满 ${autopilotConfig.value.same_account_min_interval_min} 分钟再发下一篇，发布后自动回写腾讯文档。确认开启？`,
        '确认开启连续自动托管',
        { type: 'warning', confirmButtonText: '开启托管', cancelButtonText: '取消' }
      )
    } catch {
      return
    }
  }
  autopilotLoading.value = true
  try {
    const res = await tencentBatchApi.startAutopilot(buildAutopilotPayload())
    applyAutopilotPayload(res.data, true)
    scheduleAutopilotPolling()
    ElMessage.success(res.msg || '连续自动托管已开启')
  } finally {
    autopilotLoading.value = false
  }
}

async function handleStopAutopilot() {
  autopilotLoading.value = true
  try {
    const res = await tencentBatchApi.stopAutopilot()
    applyAutopilotPayload(res.data, false)
    scheduleAutopilotPolling()
    ElMessage.info(res.msg || '已停止连续自动托管')
  } finally {
    autopilotLoading.value = false
  }
}

async function handleTriggerAutopilotNow() {
  const res = await tencentBatchApi.triggerAutopilotNow()
  applyAutopilotPayload(res.data, false)
  ElMessage.success(res.msg || '已立即触发下一轮')
}

async function jumpToRun(runId) {
  activeTab.value = 'runs'
  await loadRuns()
  await selectRun(runId)
}

onMounted(async () => {
  await refreshConfig()
  await Promise.all([
    loadAutopilotStatus(true),
    sheetUrl.value.trim() ? handleLoadSheet({ silent: true }) : Promise.resolve()
  ])
})

watch(activeTab, (tab) => {
  if (tab === 'failed') {
    loadFailedTasks()
  } else {
    stopFailedPolling()
  }
})

onUnmounted(() => {
  stopPolling()
  stopFailedPolling()
  if (autopilotTimer) {
    clearInterval(autopilotTimer)
    autopilotTimer = null
  }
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

.tb-xhs-bar {
  margin-top: 10px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.tb-xhs-pools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.tb-xhs-label {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  font-weight: 500;
}

.tb-xhs-editor {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed var(--el-border-color-lighter);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tb-xhs-editor-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.tb-xhs-hit {
  font-size: 11px;
  color: var(--el-color-danger);
  cursor: help;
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

.tb-fifo-panel {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-bottom: 12px;
}

.tb-fifo-box {
  background: var(--el-fill-color-lighter);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 10px;
}

.tb-fifo-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.tb-fifo-items {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tb-cat-sales {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}

.tb-sales-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.tb-skipped-box {
  margin-top: 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.tb-skipped-box summary {
  cursor: pointer;
  color: var(--el-color-warning);
  font-weight: 500;
}

.tb-skipped-box ul {
  margin: 6px 0 0;
  padding-left: 18px;
  max-height: 140px;
  overflow-y: auto;
}

.tb-autopilot-card.running {
  border-color: var(--el-color-success-light-3);
  box-shadow: 0 0 0 1px var(--el-color-success-light-7);
}

.tb-ap-title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.tb-ap-params {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 14px;
  margin-bottom: 10px;
}

.tb-ap-field {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--el-text-color-regular);
}

.tb-ap-status-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-lighter);
  border-radius: 6px;
  padding: 8px 10px;
}

.tb-ap-next {
  color: var(--el-color-primary);
  font-weight: 500;
}

.tb-quota-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 10px;
  font-size: 12px;
}

.tb-quota-label {
  color: var(--el-text-color-secondary);
  font-weight: 500;
}

.tb-quota-owner {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  background: var(--el-fill-color-light);
  border-radius: 6px;
  padding: 4px 8px;
}

.tb-quota-acc {
  color: var(--el-text-color-regular);
  padding: 1px 6px;
  border-radius: 4px;
  border: 1px solid transparent;
  transition: all 0.15s;
}

.tb-quota-acc.clickable {
  cursor: pointer;
}

.tb-quota-acc.clickable:hover {
  border-color: var(--el-color-primary-light-5);
  background: var(--el-bg-color);
}

.tb-quota-acc.excluded {
  color: var(--el-text-color-placeholder);
  text-decoration: line-through;
  border-style: dashed;
  border-color: var(--el-border-color);
  opacity: 0.78;
}

.tb-quota-excl {
  font-size: 10px;
  color: var(--el-color-warning-dark-2);
  margin-left: 3px;
  text-decoration: none;
  display: inline-block;
}

.tb-excl-panel {
  margin-bottom: 12px;
  padding: 8px 10px;
  background: var(--el-fill-color-lighter);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
}

.tb-excl-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.tb-excl-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 500;
  color: var(--el-text-color-regular);
}

.tb-excl-list {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--el-border-color-lighter);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tb-excl-owner-row {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.tb-excl-owner-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.tb-excl-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tb-excl-chips :deep(.el-checkbox.is-bordered) {
  margin-right: 0;
  background: var(--el-bg-color);
}

.tb-excl-chips :deep(.el-checkbox.is-excluded) {
  border-style: dashed;
  opacity: 0.72;
}

.tb-excl-tag {
  font-size: 11px;
  color: var(--el-color-warning-dark-2);
  margin-left: 3px;
}

.tb-quota-acc.full {
  color: var(--el-color-warning);
  font-weight: 600;
}

.tb-quota-acc.invalid {
  color: var(--el-color-danger);
  text-decoration: line-through;
}

.tb-quota-acc.cooling {
  color: var(--el-color-primary);
}

.tb-quota-stage {
  font-size: 11px;
  color: var(--el-text-color-secondary);
  margin: 0 2px;
}

.tb-quota-cd {
  font-size: 11px;
  color: var(--el-color-warning-dark-2);
  margin-left: 3px;
}

.tb-ap-windows-wrap {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin-bottom: 10px;
}

@media (max-width: 900px) {
  .tb-ap-windows-wrap {
    grid-template-columns: 1fr;
  }
}

.tb-ap-win-group {
  background: var(--el-fill-color-lighter);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 8px 10px;
}

.tb-ap-win-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}

.tb-ap-win-title {
  font-size: 12px;
  font-weight: 500;
  color: var(--el-text-color-regular);
}

.tb-ap-win-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.tb-ap-win-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  padding: 3px 8px;
  font-size: 12px;
}

.tb-ap-win-item.fallback {
  border-color: var(--el-color-warning-light-5);
}

.tb-time-input {
  border: none;
  background: transparent;
  font-size: 12px;
  color: var(--el-text-color-primary);
  outline: none;
  width: 78px;
}

.tb-schedule-bar {
  margin-top: 10px;
  padding: 8px 10px;
  background: var(--el-fill-color-lighter);
  border-radius: 8px;
}

.tb-schedule-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  margin-bottom: 6px;
}

.tb-slot-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tb-slot-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 8px;
  border-radius: 6px;
  font-size: 12px;
  border: 1px solid var(--el-border-color);
  background: var(--el-bg-color);
}

.tb-slot-chip.is-fallback {
  border-color: var(--el-color-warning-light-3);
  background: var(--el-color-warning-light-9);
}

.tb-slot-chip.status-done {
  border-color: var(--el-color-success-light-5);
  background: var(--el-color-success-light-9);
  color: var(--el-color-success-dark-2);
}

.tb-slot-chip.status-running {
  border-color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
  font-weight: 600;
}

.tb-slot-chip.status-skipped {
  opacity: 0.6;
  text-decoration: line-through;
}

.tb-slot-time {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-weight: 600;
}

.tb-slot-badge {
  font-size: 10px;
  padding: 0 4px;
  border-radius: 3px;
  background: var(--el-color-warning);
  color: #fff;
}

.tb-slot-meta {
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.tb-platform-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

@media (max-width: 720px) {
  .tb-platform-grid {
    grid-template-columns: 1fr;
  }
}
</style>
