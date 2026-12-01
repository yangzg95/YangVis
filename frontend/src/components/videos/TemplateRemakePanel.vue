<template>
  <main class="remake-panel">
    <a-alert
      type="info"
      show-icon
      class="remake-notice"
      message="模板直接重制 · 不生成脚本或分镜"
      description="视频模型会直接参考模板画面、人物关系与节奏，但不会返回可核对的剧情文本。重制是重新创作，不承诺逐帧一致；请确保模板和人物素材均已获授权。"
    />

    <div class="remake-grid">
      <section class="remake-card">
        <div class="remake-card-title">模板与目标人物</div>
        <video v-if="detail.template_url" :src="detail.template_url" controls preload="metadata" muted playsinline class="source-video" />
        <div v-else class="media-missing">模板文件不可用</div>
        <div class="media-caption">{{ detail.template_name || '模板视频' }} · {{ detail.duration_s }} 秒</div>
        <div v-if="detail.shots.length > 1" class="hint">
          已按模型上限自动切成 {{ detail.shots.length }} 段，按原时间顺序生成与合成；分段处可能有语义或人物一致性跳变。
        </div>
        <div class="cast-list">
          <div v-for="item in cast" :key="item.id" class="cast-item">
            <img v-if="item.thumb_url || item.url" :src="item.thumb_url || item.url" :alt="item.name" />
            <span>{{ item.name }}</span>
          </div>
        </div>
      </section>

      <section class="remake-card">
        <div class="remake-card-title">这次怎么重制</div>
        <a-form layout="vertical">
          <a-form-item label="保留 / 改变要求" required>
            <a-textarea
              v-model:value="requirement"
              :rows="7"
              :maxlength="512"
              placeholder="例如：保留原片的冲突转折和快节奏，把人物换成本项目角色，场景改为夜间家中"
            />
            <div class="hint">保存后随下一次重制生效。模型只能按这段要求和参考素材生成，不会先输出剧情供审核。</div>
          </a-form-item>
          <a-form-item>
            <a-checkbox v-model:checked="generateAudio">让视频模型同时生成原生音画</a-checkbox>
            <div class="hint">关闭时生成无声片段；开启后成片保留模型音轨，不再叠加 TTS。是否可用取决于当前视频型号。</div>
          </a-form-item>
        </a-form>
        <a-button type="primary" :loading="submitting" :disabled="Boolean(renderHint)" @click="render()">
          <VideoCameraOutlined /> {{ jobs.length ? '保存要求并重新重制全部段' : '开始直接重制' }}
        </a-button>
        <div v-if="renderHint" class="hint">{{ renderHint }}</div>
      </section>

      <section class="remake-card">
        <div class="remake-card-title">重制结果</div>
        <div v-if="detail.shots.length" class="segment-list">
          <article v-for="(item, index) in detail.shots" :key="item.id" class="segment-result">
            <div class="job-row">
              <span>{{ detail.shots.length > 1 ? `第 ${index + 1} 段` : '重制片段' }} · {{ item.start_s }}–{{ item.start_s + item.duration_s }} 秒</span>
              <a-tag :color="jobColor(item.video_job)">{{ jobText(item.video_job) }}</a-tag>
            </div>
            <video v-if="resultUrl(item)" :src="resultUrl(item)" controls preload="metadata" playsinline class="result-video" />
            <div v-else class="result-placeholder">{{ item.video_job ? jobText(item.video_job) : '等待提交' }}</div>
            <div v-if="item.video_job" class="job-detail">
              <div class="job-row"><span>视频作业 #{{ item.video_job.id }}</span><span>{{ elapsedText(item.video_job) }}</span></div>
              <div class="job-row"><span>模型</span><span>{{ item.video_job.model_name || '—' }}</span></div>
              <div class="job-row"><span>大小</span><span>{{ item.video_job.file_size ? fmtSize(item.video_job.file_size) : '—' }}</span></div>
              <a-alert v-if="item.video_job.error_msg" type="error" show-icon class="job-error" :message="item.video_job.error_msg" />
              <a-button v-if="isActive(item.video_job)" size="small" danger @click="cancel(item.video_job.id)">取消这一段</a-button>
              <a-button
                v-else-if="canRerender(item.video_job)"
                size="small"
                :loading="submitting"
                :disabled="Boolean(renderHint)"
                :title="renderHint"
                @click="render(item.id)"
              >
                <ReloadOutlined /> 重新渲染这一段
              </a-button>
            </div>
          </article>
        </div>
        <div v-else class="result-placeholder">创建项目后会自动提交；也可修改要求后重新重制</div>
      </section>
    </div>

    <section class="remake-card publish-card">
      <div class="remake-card-title">成片合成与下载</div>
      <a-space wrap>
        <a-button type="primary" :loading="composing" :disabled="Boolean(composeHint)" @click="compose">
          <VideoCameraOutlined /> 合成成片
        </a-button>
        <a-button v-if="publishSucceeded" type="primary" ghost :href="publishJob?.url" download>
          <DownloadOutlined /> 下载成片 MP4
        </a-button>
      </a-space>
      <div v-if="composeHint" class="hint">{{ composeHint }}</div>
      <div v-if="publishJob" class="publish-job">
        <div class="job-row"><span>发布作业 #{{ publishJob.id }}</span><a-tag :color="publishColor">{{ publishText }}</a-tag></div>
        <a-progress v-if="publishActive || publishSucceeded" :percent="publishPercent" :status="publishProgressStatus" size="small" />
        <div v-if="publishJob.progress" class="hint">{{ publishStageText }} · {{ publishJob.progress.detail || '处理中' }}</div>
        <div class="job-row"><span>用时</span><span>{{ elapsedText(publishJob) }}</span></div>
        <div class="job-row"><span>大小</span><span>{{ publishJob.file_size ? fmtSize(publishJob.file_size) : '—' }}</span></div>
        <a-alert v-if="publishJob.error_msg" type="error" show-icon :message="publishJob.error_msg" />
        <video v-if="publishSucceeded" :src="publishJob.url" controls preload="metadata" playsinline class="result-video publish-video" />
      </div>
    </section>
  </main>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { DownloadOutlined, ReloadOutlined, VideoCameraOutlined } from '@ant-design/icons-vue'
import { message } from 'ant-design-vue'
import { videosApi, type Character, type MediaJob, type VideoProjectDetail, type VideoShot } from '@/api'
import { errorText } from '@/utils/errors'
import { fmtElapsed, fmtSize } from '@/utils/format'

const props = defineProps<{ detail: VideoProjectDetail; characters: Character[] }>()
const emit = defineEmits<{ updated: [detail: VideoProjectDetail] }>()

const ACTIVE = ['queued', 'running', 'downloading']
const requirement = ref('')
const generateAudio = ref(false)
const submitting = ref(false)
const composing = ref(false)

const jobs = computed(() => props.detail.shots.map((item) => item.video_job).filter((item): item is MediaJob => Boolean(item)))
const jobActive = computed(() => jobs.value.some((item) => ACTIVE.includes(item.status)))
const publishJob = computed(() => props.detail.publish_job)
const publishActive = computed(() => Boolean(publishJob.value && ['queued', 'running'].includes(publishJob.value.status)))
const publishSucceeded = computed(() => publishJob.value?.status === 'succeeded' && Boolean(publishJob.value.url))
const cast = computed(() => {
  const wanted = new Set(props.detail.character_ids.map(String))
  return props.characters.filter((item) => wanted.has(String(item.id)))
})
const renderHint = computed(() => {
  if (!props.detail.shots.length || props.detail.shots.some((item) => !item.id)) return '重制任务尚未初始化，请重新创建项目'
  if (jobActive.value) return '已有重制作业在运行，请等它结束或先取消'
  if (!requirement.value.trim()) return '请写清模板里要保留什么、改变什么'
  return ''
})
const composeHint = computed(() => {
  if (!props.detail.shots.length || props.detail.shots.some((item) => !resultUrl(item))) {
    return `请先让全部 ${props.detail.shots.length || 1} 段重制成功`
  }
  if (publishActive.value) return '成片正在合成中，请等它结束'
  return ''
})
function resultUrl(item: VideoShot): string {
  return item.video_job?.status === 'succeeded' ? item.video_job.url : ''
}

function isActive(item?: MediaJob | null): boolean {
  return Boolean(item && ACTIVE.includes(item.status))
}

function canRerender(item?: MediaJob | null): boolean {
  return Boolean(item && ['failed', 'cancelled', 'expired'].includes(item.status))
}

function jobColor(item?: MediaJob | null): string {
  return ({
    queued: 'default', running: 'processing', downloading: 'processing', succeeded: 'success',
    failed: 'error', cancelled: 'warning', expired: 'warning',
  } as Record<string, string>)[item?.status || ''] || 'default'
}
const publishText = computed(() => ({ queued: '排队中', running: '合成中', succeeded: '已合成', failed: '合成失败' } as Record<string, string>)[publishJob.value?.status || ''] || '—')
const publishColor = computed(() => ({ queued: 'default', running: 'processing', succeeded: 'success', failed: 'error' } as Record<string, string>)[publishJob.value?.status || ''] || 'default')
const publishPercent = computed(() => publishSucceeded.value ? 100 : Math.max(0, Math.min(100, publishJob.value?.progress?.percent ?? 0)))
const publishProgressStatus = computed((): 'active' | 'exception' | 'success' => publishJob.value?.status === 'failed' ? 'exception' : publishSucceeded.value ? 'success' : 'active')
const publishStageText = computed(() => ({
  queued: '等待开始', validating: '检查视频', concat: '封装视频', reencode: '重编码',
  voiceover: '处理音轨', mux: '封装音视频', storing: '保存成片', succeeded: '合成完成', failed: '合成失败',
}[publishJob.value?.progress?.stage || ''] || publishText.value))

watch(() => props.detail.id, reset, { immediate: true })
watch(() => props.detail.requirement, (value) => { requirement.value = value || '' })
watch(() => props.detail.params.generate_audio, (value) => { generateAudio.value = value })

function reset() {
  requirement.value = props.detail.requirement || ''
  generateAudio.value = props.detail.params.generate_audio
}

function elapsedText(item: { elapsed_ms: number | null; created_at: string | null }): string {
  if (item.elapsed_ms != null) return fmtElapsed(item.elapsed_ms)
  if (!item.created_at) return '—'
  const started = new Date(item.created_at).getTime()
  return Number.isFinite(started) ? fmtElapsed(Math.max(0, Date.now() - started)) : '—'
}

function jobText(item?: MediaJob | null): string {
  if (!item) return '未提交'
  return { queued: '排队中', running: '重制中', downloading: '转存中', succeeded: '已完成', failed: '失败', cancelled: '已取消', expired: '超时未完成' }[item.status] || item.status
}

async function render(shotId?: number) {
  if (renderHint.value) return
  submitting.value = true
  try {
    const saved = await videosApi.save(props.detail.id, {
      requirement: requirement.value.trim(),
      params: { ...props.detail.params, generate_audio: generateAudio.value, tts_enabled: false, chain_clips: false },
    })
    emit('updated', saved)
    const targetIds = saved.shots.map((item) => item.id).filter((id): id is number => Boolean(id))
    if (targetIds.length !== saved.shots.length || !targetIds.length) throw new Error('重制任务尚未初始化')
    const submitIds = shotId === undefined ? targetIds : targetIds.filter((id) => id === shotId)
    if (!submitIds.length) throw new Error('这一段已不存在，请刷新后重试')
    emit('updated', await videosApi.renderClips(props.detail.id, submitIds))
    message.success(shotId === undefined
      ? `已按最新要求开始直接重制，共 ${submitIds.length} 段`
      : '已按最新要求开始重新渲染这一段')
  } catch (err) {
    message.error(errorText(err, '重制发起失败'))
  } finally {
    submitting.value = false
  }
}

async function cancel(jobId: number) {
  try {
    emit('updated', await videosApi.cancelJob(props.detail.id, jobId))
    message.success('已取消重制作业')
  } catch (err) {
    message.error(errorText(err, '取消失败'))
  }
}

async function compose() {
  if (composeHint.value) return
  composing.value = true
  try {
    emit('updated', await videosApi.compose(props.detail.id, false))
    message.success(props.detail.params.generate_audio ? '已开始合成，保留模型原生音轨' : '已开始合成成片')
  } catch (err) {
    message.error(errorText(err, '合成发起失败'))
  } finally {
    composing.value = false
  }
}
</script>

<style scoped>
.remake-panel { flex: 1; min-height: 0; overflow: auto; padding: 12px 16px 16px; }
.remake-notice { margin-bottom: 12px; }
.remake-grid { display: grid; grid-template-columns: minmax(220px, .9fr) minmax(300px, 1.2fr) minmax(260px, 1fr); gap: 12px; }
.remake-card { min-width: 0; padding: 12px; border: 1px solid var(--hairline); border-radius: var(--radius-md, 10px); background: var(--surface); }
.remake-card-title { margin-bottom: 10px; color: var(--text-3); font-size: var(--fs-xs); font-weight: 600; }
.source-video, .result-video { display: block; width: 100%; max-height: 340px; border-radius: 8px; background: #000; }
.source-video { aspect-ratio: 9 / 16; object-fit: contain; }
.media-caption { margin-top: 6px; color: var(--text-3); font-size: var(--fs-xs); overflow-wrap: anywhere; }
.cast-list { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
.cast-item { display: flex; align-items: center; gap: 6px; font-size: var(--fs-xs); }
.cast-item img { width: 32px; height: 32px; object-fit: cover; border-radius: 50%; }
.media-missing, .result-placeholder { display: flex; align-items: center; justify-content: center; min-height: 120px; padding: 12px; border-radius: 8px; background: var(--surface-2); color: var(--text-3); font-size: var(--fs-xs); text-align: center; }
.segment-list { display: flex; flex-direction: column; gap: 12px; }
.segment-result { min-width: 0; }
.segment-result + .segment-result { padding-top: 12px; border-top: 1px solid var(--hairline); }
.hint { margin-top: 6px; color: var(--text-3); font-size: var(--fs-xs); line-height: 1.6; }
.job-detail, .publish-job { display: flex; flex-direction: column; gap: 7px; margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--hairline); font-size: var(--fs-xs); }
.job-row { display: flex; justify-content: space-between; gap: 10px; }
.job-error { margin-top: 4px; }
.publish-card { margin-top: 12px; }
.publish-video { max-width: 360px; }
@media (max-width: 1180px) { .remake-grid { grid-template-columns: 1fr; } }
</style>
