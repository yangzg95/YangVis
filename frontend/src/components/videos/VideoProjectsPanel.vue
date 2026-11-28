<template>
  <div class="video-projects-panel">
    <a-alert
      v-if="!chatReady"
      type="warning"
      show-icon
      class="gate-alert"
      message="未配置可用的对话模型"
      description="创作卡与分镜由一条内置流程产出，它用的是用途为「对话」的模型。请先添加、通过连通性测试并设为默认。"
    >
      <template #action>
        <a-button size="small" type="primary" @click="goToSettings">去配置</a-button>
      </template>
    </a-alert>

    <a-alert
      v-else-if="!imageReady"
      type="info"
      show-icon
      class="gate-alert"
      message="还没配出图的模型"
      description="脚本可以先写，但首帧渲染要用用途为「图片」的模型：到设置里添加、测通并设为默认后才能出片。"
    >
      <template #action>
        <a-button size="small" @click="goToSettings">去配置</a-button>
      </template>
    </a-alert>

    <div class="toolbar toolbar--between toolbar--snug">
      <a-space :size="12" wrap>
        <a-input-search
          v-model:value="keyword"
          placeholder="按标题搜"
          allow-clear
          size="small"
          class="keyword-search"
          @search="load"
        />
        <a-select v-model:value="order" size="small" class="order-filter" @change="load">
          <a-select-option value="updated_desc">最近更新</a-select-option>
          <a-select-option value="updated_asc">最早更新</a-select-option>
          <a-select-option value="created_desc">最新创建</a-select-option>
          <a-select-option value="created_asc">最早创建</a-select-option>
        </a-select>
        <span class="muted">
          {{ filteredProjects.length === projects.length
            ? `共 ${projects.length} 条片子`
            : `筛出 ${filteredProjects.length} / ${projects.length} 条片子` }}
        </span>
        <a-select v-model:value="lifecycleFilter" size="small" class="lifecycle-filter">
          <a-select-option value="">全部制作进度</a-select-option>
          <a-select-opt-group label="脚本">
            <a-select-option value="script:pending">待生成</a-select-option>
            <a-select-option value="script:active">生成中</a-select-option>
            <a-select-option value="script:done">已生成</a-select-option>
            <a-select-option value="script:attention">脚本失败</a-select-option>
          </a-select-opt-group>
          <a-select-opt-group label="首帧">
            <a-select-option value="frames:pending">待渲染</a-select-option>
            <a-select-option value="frames:active">渲染中</a-select-option>
            <a-select-option value="frames:partial">部分完成</a-select-option>
            <a-select-option value="frames:done">已完成</a-select-option>
            <a-select-option value="frames:attention">需处理</a-select-option>
          </a-select-opt-group>
          <a-select-opt-group label="片段">
            <a-select-option value="clips:pending">待渲染</a-select-option>
            <a-select-option value="clips:active">渲染中</a-select-option>
            <a-select-option value="clips:partial">部分完成</a-select-option>
            <a-select-option value="clips:done">已完成</a-select-option>
            <a-select-option value="clips:attention">需处理</a-select-option>
          </a-select-opt-group>
          <a-select-opt-group label="成片">
            <a-select-option value="publish:blocked">待片段</a-select-option>
            <a-select-option value="publish:pending">待合成</a-select-option>
            <a-select-option value="publish:active">合成中</a-select-option>
            <a-select-option value="publish:done">已合成</a-select-option>
            <a-select-option value="publish:attention">合成失败</a-select-option>
          </a-select-opt-group>
        </a-select>
      </a-space>
      <a-button type="primary" :disabled="!chatReady" @click="openCreate">
        <PlusOutlined /> 新建短视频
      </a-button>
    </div>

    <a-table
      :columns="columns"
      :data-source="filteredProjects"
      :loading="loading"
      row-key="id"
      size="middle"
      :pagination="false"
      :scroll="{ x: 'max-content' }"
    >
      <template #bodyCell="{ column, record }">
        <template v-if="column.key === 'cover'">
          <img v-if="record.cover_url" class="cover-thumb" :src="record.cover_url" alt="" />
          <span v-else class="cover-thumb cover-empty">9:16</span>
        </template>
        <template v-else-if="column.key === 'title'">
          <div class="cell-title">{{ record.title }}</div>
          <div class="cell-sub">
            {{ platformText(record.platform) }} · {{ record.shot_count }} 镜 ·
            {{ record.duration_s }} 秒
          </div>
        </template>
        <template v-else-if="column.key === 'script'">
          <!-- 脚本状态来自认领这条片子的运行，点它直接看那次运行的现场。 -->
          <a-tooltip :title="statusHint(record.status, record.error_msg)">
            <a-tag
              :color="lifecycleFor(record, 'script').color"
              class="run-tag"
              @click="openRuns(record)"
            >
              <LoadingOutlined v-if="record.status === 'analyzing'" />
              {{ lifecycleFor(record, 'script').text }}
            </a-tag>
          </a-tooltip>
        </template>
        <template v-else-if="['frames', 'clips', 'publish'].includes(column.key)">
          <a-tooltip :title="lifecycleFor(record, column.key).hint">
            <div class="lifecycle-cell">
              <a-tag :color="lifecycleFor(record, column.key).color">
                <LoadingOutlined v-if="lifecycleFor(record, column.key).state === 'active'" />
                {{ lifecycleFor(record, column.key).text }}
              </a-tag>
              <div v-if="lifecycleFor(record, column.key).detail" class="stage-detail">
                {{ lifecycleFor(record, column.key).detail }}
                <span v-if="lifecycleFor(record, column.key).attention" class="stage-attention">
                  · {{ lifecycleFor(record, column.key).attention }} 需处理
                </span>
              </div>
            </div>
          </a-tooltip>
        </template>
        <template v-else-if="column.key === 'updated_at'">
          <span class="muted">{{ fmtDateTime(record.updated_at) }}</span>
        </template>
        <template v-else-if="column.key === 'actions'">
          <a-space :size="4" wrap>
            <a-button size="small" type="link" @click="openWorkbench(record)">工作台</a-button>
            <a-popconfirm
              title="重新生成会整包替换创作卡、口播文案与全部分镜（含已保存内容），已渲出的首帧与片段将不再挂在新镜头上，确认继续？"
              ok-text="重新生成"
              cancel-text="取消"
              @confirm="onRegenerate(record)"
            >
              <a-button
                size="small"
                type="link"
                :disabled="!chatReady || record.status === 'analyzing'"
              >
                重新生成
              </a-button>
            </a-popconfirm>
            <a-popconfirm
              title="确认删除这条短视频？首帧与封面文件会一并从服务器上删除。"
              ok-text="删除"
              cancel-text="取消"
              @confirm="onRemove(record)"
            >
              <a-button size="small" type="link" danger :disabled="hasActiveVideoWork(record)">
                删除
              </a-button>
            </a-popconfirm>
          </a-space>
        </template>
      </template>
      <template #emptyText>
        <a-empty
          :image="simpleEmpty"
          :description="emptyText"
        />
      </template>
    </a-table>

    <!-- 新建：想法一次性给全，脚本跑完再进工作台逐镜调。 -->
    <a-modal
      v-model:open="createModal.open"
      title="新建短视频"
      :confirm-loading="createModal.submitting"
      ok-text="生成脚本"
      cancel-text="取消"
      width="640px"
      @ok="onCreate"
    >
      <a-form layout="vertical" class="create-form">
        <a-form-item label="想法" required>
          <a-textarea
            v-model:value="createModal.idea"
            :rows="3"
            :maxlength="4000"
            placeholder="一句话说清这条片子要讲什么、给谁看。例如：教普通打工人三步做出老板看得懂的季度复盘"
          />
        </a-form-item>
        <a-form-item label="标题（可选）">
          <a-input
            v-model:value="createModal.title"
            :maxlength="128"
            placeholder="留空则由生成结果里的标题补上"
          />
        </a-form-item>
        <a-form-item label="发布平台">
          <a-radio-group v-model:value="createModal.platform" button-style="solid" size="small">
            <a-radio-button value="douyin">抖音</a-radio-button>
            <a-radio-button value="kuaishou">快手</a-radio-button>
            <a-radio-button value="other">通用</a-radio-button>
          </a-radio-group>
          <div class="hint">平台只影响策划师对节奏与时长的偏好，不写死任何平台规则。</div>
        </a-form-item>
        <a-form-item label="内容模式">
          <a-radio-group v-model:value="createModal.mode" button-style="solid" size="small" @change="onModeChange">
            <a-radio-button value="standard">单线表达</a-radio-button>
            <a-radio-button value="drama">剧情对手戏</a-radio-button>
          </a-radio-group>
          <div class="hint">剧情模式会围绕人物目标、冲突、转折与结果生成多轮对白，并在分镜里标出所属节拍。</div>
        </a-form-item>
        <a-form-item label="成片目标时长（可选）">
          <a-input-number
            v-model:value="createModal.durationS"
            :min="5"
            :max="60"
            :step="5"
            placeholder="留空＝由策划师按选题定"
            style="width: 100%"
          />
          <div class="hint">单位秒，5-60。定下来后分镜会按它分配每一镜的时长。</div>
        </a-form-item>
        <a-form-item label="出场角色（可选）">
          <a-select
            v-model:value="createModal.characterIds"
            mode="multiple"
            :max-tag-count="3"
            :options="characterOptions"
            :placeholder="`从人物库选角色，最多 ${MAX_CHARACTERS_PER_PROJECT} 个`"
            @change="onCastChange"
            :not-found-content="characters.length ? '没有匹配的角色' : '人物库还是空的'"
            option-filter-prop="label"
            show-search
            allow-clear
          >
            <template #option="opt">
              <span class="cast-option">
                <img v-if="opt.character?.thumb_url || opt.character?.url" class="cast-option-avatar"
                  :src="opt.character.thumb_url || opt.character.url" :alt="opt.label" loading="lazy" />
                <span class="cast-option-text">
                  <span>{{ opt.label }}</span>
                  <span class="cast-option-sub">{{ opt.character?.persona || '未填写人设' }}</span>
                </span>
              </span>
            </template>
          </a-select>
          <div class="hint">
            角色档案会喂给策划师与分镜师，形象图在渲染时自动注入每个镜头；最多
            {{ MAX_CHARACTERS_PER_PROJECT }} 个，也可以建好项目后在工作台调整。
          </div>
        </a-form-item>
        <a-form-item label="补充要求（可选）">
          <a-input
            v-model:value="createModal.requirement"
            :maxlength="512"
            placeholder="例如：前 3 秒给结论，别出现公司名，结尾带一句行动号召"
          />
        </a-form-item>
        <template v-if="createModal.mode === 'drama' && createModal.story">
          <a-form-item label="一句话故事" required>
            <a-textarea
              v-model:value="createModal.story.logline"
              :rows="2"
              :maxlength="512"
              placeholder="例如：两个同事争项目主导权，甲方临时改需求逼他们合作"
            />
          </a-form-item>
          <a-form-item label="冲突双方" required>
            <a-select
              v-model:value="createModal.story.conflict.party_ids"
              mode="multiple"
              :max-tag-count="4"
              :options="conflictPartyOptions"
              placeholder="从上方已选角色中挑至少两个"
              option-filter-prop="label"
              show-search
              allow-clear
            />
            <div class="hint">必须有至少两个不同角色，剧情才会出现真正的对手戏。</div>
          </a-form-item>
          <a-row :gutter="12">
            <a-col :span="12">
              <a-form-item label="冲突筹码">
                <a-input
                  v-model:value="createModal.story.conflict.stake"
                  :maxlength="256"
                  placeholder="例如：项目主导权"
                />
              </a-form-item>
            </a-col>
            <a-col :span="12">
              <a-form-item label="关键转折">
                <a-input
                  v-model:value="createModal.story.conflict.turn"
                  :maxlength="256"
                  placeholder="例如：甲方突然改需求"
                />
              </a-form-item>
            </a-col>
          </a-row>
          <a-form-item label="结局方向">
            <a-input
              v-model:value="createModal.story.conflict.outcome"
              :maxlength="256"
              placeholder="例如：两人放下分歧，一起交付"
            />
          </a-form-item>
        </template>
      </a-form>
    </a-modal>

    <!-- 进度与失败原因都长在这次项目的运行记录上，这里就是它的入口。 -->
    <WorkflowRunsDrawer
      v-model:open="runsOpen"
      :workflow="null"
      :subject="runsSubject"
      @changed="load"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, h, onActivated, onDeactivated, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { LoadingOutlined, PlusOutlined } from '@ant-design/icons-vue'
import { Button, Empty, message, notification } from 'ant-design-vue'
import {
  charactersApi,
  MAX_CHARACTERS_PER_PROJECT,
  settingsApi,
  videosApi,
  type Character,
  type VideoMode,
  type VideoPlatform,
  type VideoProjectItem,
  type VideoProjectStatus,
  type VideoStory,
  type WorkflowRunSubject,
} from '@/api'
import WorkflowRunsDrawer from '@/components/WorkflowRunsDrawer.vue'
import { errorText } from '@/utils/errors'
import { fmtDateTime } from '@/utils/format'
import { createPollLoop } from '@/utils/polling'
import {
  hasActiveVideoWork,
  matchesVideoLifecycle,
  videoLifecycleStage,
  type VideoLifecycleStage,
} from '@/utils/videoLifecycle'

// 智能应用 · 短视频列表（短视频页的「片子」页签）：脚本、首帧、片段与成片各有事实源，本面板只做摘要。
// 脚本沿用工作流状态；首帧与片段汇总当前镜头的 media_job；成片取最近 publish_job。
// 任何阶段还在活动都继续轮询，但筛选只改变展示，不影响完整列表的进度跟随。

const router = useRouter()
const simpleEmpty = Empty.PRESENTED_IMAGE_SIMPLE

const projects = ref<VideoProjectItem[]>([])
const loading = ref(false)
const chatReady = ref(true)
const imageReady = ref(true)
const lifecycleFilter = ref('')
// 标题搜索走后端（回车触发）；排序白名单在后端兜底，这里只存选中值。
const keyword = ref('')
const order = ref('updated_desc')
const filteredProjects = computed(() =>
  projects.value.filter((item) => matchesVideoLifecycle(item, lifecycleFilter.value)),
)

const emptyText = computed(() => {
  if (keyword.value.trim()) return '没有标题匹配的短视频'
  if (lifecycleFilter.value) return '没有符合当前制作进度的短视频'
  return '还没有短视频，写一句想法生成第一版分镜'
})

const columns = [
  { key: 'cover', title: '封面', width: 72 },
  { key: 'title', title: '片子', dataIndex: 'title', ellipsis: true, width: 260 },
  { key: 'script', title: '脚本', dataIndex: 'status', width: 110 },
  { key: 'frames', title: '首帧', width: 140 },
  { key: 'clips', title: '片段', width: 140 },
  { key: 'publish', title: '成片', width: 120 },
  { key: 'updated_at', title: '更新时间', dataIndex: 'updated_at', width: 180 },
  { key: 'actions', title: '操作', width: 230 },
]

const runsOpen = ref(false)
const runsSubject = ref<WorkflowRunSubject | null>(null)

function openRuns(record: VideoProjectItem) {
  runsSubject.value = { kind: 'video-project', ref: record.id, label: record.title }
  runsOpen.value = true
}

function lifecycleFor(record: VideoProjectItem, key: string) {
  return videoLifecycleStage(record, key as VideoLifecycleStage)
}

/** 状态标签的悬浮说明：失败时先给原因，再告诉这点会开什么。 */
function statusHint(status: VideoProjectStatus | string, errorMsg: string | null): string {
  return status === 'error' && errorMsg ? `${errorMsg} · 点击查看运行记录` : '点击查看运行记录'
}

const createModal = reactive<{
  open: boolean
  submitting: boolean
  idea: string
  title: string
  platform: VideoPlatform
  durationS: number | null
  requirement: string
  characterIds: string[]
  mode: VideoMode
  story: VideoStory | null
}>({
  open: false,
  submitting: false,
  idea: '',
  title: '',
  platform: 'douyin',
  durationS: null,
  requirement: '',
  characterIds: [],
  mode: 'standard',
  story: null,
})

// 人物库清单只在打开新建弹窗时取一次：角色是低频变动数据，不值得跟列表轮询。
const characters = ref<Character[]>([])
const characterOptions = computed(() =>
  characters.value.map((item) => ({
    value: String(item.id),
    label: item.name,
    character: item,
  })),
)
const conflictPartyOptions = computed(() =>
  characterOptions.value.filter((item) => createModal.characterIds.includes(item.value)),
)

function emptyStory(): VideoStory {
  return {
    logline: '',
    relationships: [],
    conflict: { party_ids: [], stake: '', turn: '', outcome: '' },
    cast_goals: [],
    beats: [],
    shot_beats: [],
  }
}

function onModeChange() {
  if (createModal.mode === 'drama' && !createModal.story) createModal.story = emptyStory()
}

function onCastChange(ids: string[]) {
  // 多选组件自身不卡上限：在变更处截断并提示，比静默选不上更好解释。
  if (ids.length > MAX_CHARACTERS_PER_PROJECT) {
    message.warning(`一条片子最多选 ${MAX_CHARACTERS_PER_PROJECT} 个出场角色`)
    createModal.characterIds = ids.slice(0, MAX_CHARACTERS_PER_PROJECT)
  } else {
    createModal.characterIds = ids
  }
  if (createModal.story) {
    createModal.story.conflict.party_ids = createModal.story.conflict.party_ids.filter((id) =>
      createModal.characterIds.includes(id),
    )
  }
}

async function loadCharacters() {
  try {
    const data = await charactersApi.list({ limit: 200 })
    characters.value = data.items
  } catch {
    // 读不出来不阻断建档：角色本来就是可选项，提交时后端还会再校一遍。
    characters.value = []
  }
}

function openCreate() {
  createModal.open = true
  createModal.submitting = false
  createModal.idea = ''
  createModal.title = ''
  createModal.platform = 'douyin'
  createModal.durationS = null
  createModal.requirement = ''
  createModal.characterIds = []
  createModal.mode = 'standard'
  createModal.story = null
  void loadCharacters()
}

// ---- 加载与轮询 --------------------------------------------------------------

// 上一次看到的状态，用来识别「刚生成完」这个跃迁：完成提示做成带按钮的通知，
// 由用户点进工作台——轮询回调里直接导航会把人正在看的列表跳走。
const lastStatus = new Map<number, VideoProjectStatus | string>()

async function load() {
  loading.value = true
  try {
    const result = await videosApi.list({
      q: keyword.value.trim() || undefined,
      order: order.value,
    })
    projects.value = result.items
    for (const item of result.items) {
      const previous = lastStatus.get(item.id)
      if (previous === 'analyzing' && item.status !== 'analyzing') notifyFinished(item)
      lastStatus.set(item.id, item.status)
    }
  } finally {
    loading.value = false
  }
  syncPolling()
}

function notifyFinished(item: VideoProjectItem) {
  if (item.status === 'ready') {
    notification.success({
      key: `video-script-${item.id}`,
      message: `《${item.title}》分镜已生成`,
      description: `${item.shot_count} 个镜头，可在工作台里逐镜调整并渲首帧`,
      btn: () =>
        h(
          Button,
          { size: 'small', type: 'primary', onClick: () => openWorkbench(item) },
          () => '打开工作台',
        ),
    })
  } else {
    notification.error({
      key: `video-script-${item.id}`,
      message: `《${item.title}》脚本生成失败`,
      description: item.error_msg || '模型没有返回可用结构，可重新生成',
    })
  }
}

// 四个阶段都可能后台推进；失败退避、页面隐藏暂停见 utils/polling.ts。
const pollLoop = createPollLoop(load, {
  shouldContinue: () => projects.value.some(hasActiveVideoWork),
})

function syncPolling() {
  if (projects.value.some(hasActiveVideoWork)) pollLoop.start()
  else pollLoop.stop()
}

async function loadReadiness() {
  try {
    const status = await settingsApi.status()
    chatReady.value = status.chat.ready
    imageReady.value = status.image.ready
  } catch {
    // 状态接口失败时按可用处理，真正的报错会在提交时冒出来。
    chatReady.value = true
    imageReady.value = true
  }
}

// 点搜索框的清除叉不触发 search，这里兜一道：关键字被清空就回到全量。
watch(keyword, (value) => {
  if (!value.trim()) void load()
})

// ---- 操作 --------------------------------------------------------------------

function openWorkbench(record: VideoProjectItem) {
  // 任一渲染阶段有失败/超时镜头时带 attention 标记，工作台落地后自动选到第一个问题镜。
  const hasAttention = (['frames', 'clips', 'publish'] as const).some(
    (stage) => lifecycleFor(record, stage).attention > 0,
  )
  router.push({
    name: 'VideoWorkbench',
    params: { id: record.id },
    query: hasAttention ? { attention: '1' } : undefined,
  })
}

function goToSettings() {
  router.push('/system/settings')
}

async function onCreate() {
  if (!createModal.idea.trim()) {
    message.warning('请先写一句想法')
    return
  }
  if (createModal.mode === 'drama') {
    if (!createModal.story?.logline.trim()) {
      message.warning('剧情模式先写一句故事主线')
      return
    }
    if (createModal.story.conflict.party_ids.length < 2) {
      message.warning('剧情模式至少选两个冲突角色')
      return
    }
  }
  createModal.submitting = true
  try {
    await videosApi.create({
      idea: createModal.idea.trim(),
      title: createModal.title.trim() || undefined,
      platform: createModal.platform,
      duration_s: createModal.durationS ?? undefined,
      requirement: createModal.requirement.trim() || undefined,
      character_ids: createModal.characterIds,
      mode: createModal.mode,
      story: createModal.mode === 'drama' ? createModal.story ?? undefined : undefined,
    })
    createModal.open = false
    message.success('已开始生成脚本，稍后在工作台里逐镜调整')
    await load()
  } catch (err) {
    message.error(errorText(err, '创建失败'))
  } finally {
    createModal.submitting = false
  }
}

async function onRegenerate(record: VideoProjectItem) {
  try {
    await videosApi.regenerate(record.id, {})
    message.success('已开始重新生成')
    await load()
  } catch (err) {
    message.error(errorText(err, '重新生成失败'))
  }
}

async function onRemove(record: VideoProjectItem) {
  try {
    await videosApi.remove(record.id)
    message.success('已删除')
    await load()
  } catch (err) {
    message.error(errorText(err, '删除失败'))
  }
}

// ---- 展示辅助 ----------------------------------------------------------------

function platformText(platform: VideoPlatform | string): string {
  return { douyin: '抖音', kuaishou: '快手', other: '通用' }[platform] || platform
}

onMounted(() => {
  void Promise.all([loadReadiness(), load()])
})

// keep-alive：切去别的标签页时停表，回来时按当前状态恢复。
onDeactivated(() => pollLoop.stop())

onActivated(() => {
  syncPolling()
  // 从工作台返回时立即带出最新渲染进度；首次 mounted 正在加载时不重复请求。
  if (!loading.value) void load()
  void loadReadiness()
})

onUnmounted(() => pollLoop.stop())
</script>

<style scoped>
.gate-alert {
  margin-bottom: 12px;
}

.cover-thumb {
  display: block;
  width: 40px;
  height: 71px;
  object-fit: cover;
  border-radius: 6px;
  background: var(--surface-raised, rgba(0, 0, 0, 0.03));
}

.cover-empty {
  color: var(--text-3);
  font-size: var(--fs-xs);
  display: flex;
  align-items: center;
  justify-content: center;
  border: 1px dashed var(--hairline);
}

.cell-title {
  font-weight: 600;
}

.cell-sub {
  color: var(--text-3);
  font-size: var(--fs-xs);
  margin-top: 2px;
}

.lifecycle-filter {
  width: 190px;
  text-align: left;
}

.keyword-search {
  width: 180px;
}

.order-filter {
  width: 120px;
  text-align: left;
}

.lifecycle-cell {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}

.lifecycle-cell :deep(.ant-tag) {
  margin-inline-end: 0;
}

.stage-detail {
  color: var(--text-3);
  font-size: var(--fs-xs);
}

.stage-attention {
  color: var(--danger, #cf1322);
}

.create-form :deep(.ant-form-item) {
  margin-bottom: 14px;
}

.cast-option {
  display: flex;
  align-items: center;
  gap: 8px;
}

.cast-option-avatar {
  width: 32px;
  height: 32px;
  border-radius: 6px;
  object-fit: cover;
  background: var(--surface-2);
}

.cast-option-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.cast-option-sub {
  color: var(--text-3);
  font-size: var(--fs-xs);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
</style>
