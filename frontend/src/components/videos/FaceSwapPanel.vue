<template>
  <main class="face-panel">
    <a-alert type="info" show-icon class="face-notice" message="原片换脸 · 保持动作与镜头">
      <template #description>
        仅替换目标人脸，保持原片动作、镜头与节奏；成片保留原片音轨，不去水印。
        原片没有音轨时，成片无声。请仅处理已获授权的内容。
        <template v-if="isVolcengine">
          当前为火山 AI MediaKit：不支持换脸强度；多人视频会替换每帧最大的人脸，跨镜头可能切换人物。
          试换会在服务端先裁出 3 秒 MP4，全片自动归一为最高 1080P MP4，产物及时转存本地。
        </template>
      </template>
    </a-alert>

    <div class="face-grid">
      <section class="face-card">
        <div class="face-card-title">原片与目标人物</div>
        <div class="face-media-grid">
          <div>
            <video v-if="detail.template_url" :src="detail.template_url" controls preload="metadata" muted playsinline />
            <div v-else class="media-missing">原片文件不可用</div>
            <div class="media-caption">{{ detail.template_name || '原片模板' }} · {{ sourceDuration }} 秒</div>
          </div>
          <div>
            <img v-if="target?.thumb_url || target?.url" :src="target?.thumb_url || target?.url" :alt="target?.name || '目标人物'" />
            <div v-else class="media-missing">目标形象图不可用</div>
            <div class="media-caption">{{ target?.name || `人物 #${detail.face_swap?.character_id || '—'}` }}</div>
          </div>
        </div>
        <div class="face-facts">
          <div><span>换脸强度</span><strong>{{ isVolcengine ? '火山协议不支持' : detail.face_swap?.strength ?? 0.8 }}</strong></div>
          <div><span>授权确认</span><a-tag :color="detail.face_swap?.consent_confirmed ? 'success' : 'error'">{{ detail.face_swap?.consent_confirmed ? '已确认' : '未确认' }}</a-tag></div>
        </div>
      </section>

      <section class="face-card">
        <div class="face-card-title">3 秒试换</div>
        <video v-if="previewUrl" :src="previewUrl" controls preload="metadata" playsinline class="result-video" />
        <div v-else class="result-placeholder">{{ preview ? jobText(preview) : '创建项目后会自动开始 3 秒试换' }}</div>
        <div v-if="preview" class="swap-job">
          <div class="job-row"><span>试换作业 #{{ preview.id }}</span><a-tag :color="jobColor(preview)">{{ jobText(preview) }}</a-tag></div>
          <div class="job-row"><span>用时</span><span>{{ elapsedText(preview) }}</span></div>
          <div class="job-row"><span>模型</span><span>{{ preview.model_name || '—' }}</span></div>
          <div class="job-row"><span>大小</span><span>{{ preview.file_size ? fmtSize(preview.file_size) : '—' }}</span></div>
          <a-alert v-if="preview.error_msg" type="error" show-icon class="job-error" :message="preview.error_msg" />
          <a-button v-if="isJobActive(preview)" size="small" danger class="cancel-job" @click="cancelJob(preview.id)">取消</a-button>
        </div>
        <a-button size="small" :loading="submittingPreview" :disabled="swapActive || Boolean(fullSucceeded)" @click="render(true)">
          <PlayCircleOutlined /> {{ preview ? '重跑 3 秒试换' : '开始 3 秒试换' }}
        </a-button>
      </section>

      <section class="face-card">
        <div class="face-card-title">全片换脸</div>
        <video v-if="fullUrl" :src="fullUrl" controls preload="metadata" playsinline class="result-video" />
        <div v-else class="result-placeholder">{{ full ? jobText(full) : fullBlockHint }}</div>
        <div v-if="full" class="swap-job">
          <div class="job-row"><span>全片作业 #{{ full.id }}</span><a-tag :color="jobColor(full)">{{ jobText(full) }}</a-tag></div>
          <div class="job-row"><span>用时</span><span>{{ elapsedText(full) }}</span></div>
          <div class="job-row"><span>模型</span><span>{{ full.model_name || '—' }}</span></div>
          <div class="job-row"><span>大小</span><span>{{ full.file_size ? fmtSize(full.file_size) : '—' }}</span></div>
          <a-alert v-if="full.error_msg" type="error" show-icon class="job-error" :message="full.error_msg" />
          <a-button v-if="isJobActive(full)" size="small" danger class="cancel-job" @click="cancelJob(full.id)">取消</a-button>
        </div>
        <a-button type="primary" size="small" :loading="submittingFull" :disabled="Boolean(fullBlockHint)" @click="render(false)">
          <VideoCameraOutlined /> {{ full?.status === 'failed' ? '重试生成全片' : '生成全片' }}
        </a-button>
        <div v-if="fullBlockHint" class="hint">{{ fullBlockHint }}</div>
      </section>
    </div>

    <section class="face-card publish-card">
      <div class="face-card-title">成片合成与下载</div>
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
        <a-alert v-if="publishJob.error_msg" type="error" show-icon class="job-error" :message="publishJob.error_msg" />
        <video v-if="publishSucceeded" :src="publishJob.url" controls preload="metadata" playsinline class="result-video publish-video" />
      </div>
    </section>
  </main>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { DownloadOutlined, PlayCircleOutlined, VideoCameraOutlined } from '@ant-design/icons-vue'
import { message } from 'ant-design-vue'
import { videosApi, type Character, type MediaJob, type VideoProjectDetail } from '@/api'
import { errorText } from '@/utils/errors'
import { fmtElapsed, fmtSize } from '@/utils/format'

const props = defineProps<{ detail: VideoProjectDetail; characters: Character[] }>()
const emit = defineEmits<{ updated: [detail: VideoProjectDetail]; settings: [] }>()

const ACTIVE = ['queued', 'running', 'downloading']
const PUBLISH_ACTIVE = ['queued', 'running']
const submittingPreview = ref(false)
const submittingFull = ref(false)
const composing = ref(false)

const preview = computed(() => props.detail.face_swap?.preview_job)
const full = computed(() => props.detail.face_swap?.full_job)
const publishJob = computed(() => props.detail.publish_job)
const target = computed(() => props.characters.find((item) => String(item.id) === props.detail.face_swap?.character_id))
const sourceDuration = computed(() => props.detail.face_swap?.source_duration_s ?? '—')
const isVolcengine = computed(() => props.detail.face_swap?.provider === 'volcengine')
const previewUrl = computed(() => preview.value?.status === 'succeeded' ? preview.value.url : '')
const fullUrl = computed(() => full.value?.status === 'succeeded' ? full.value.url : '')
const previewSucceeded = computed(() => Boolean(previewUrl.value))
const fullSucceeded = computed(() => Boolean(fullUrl.value))
const swapActive = computed(() => [preview.value, full.value].some((job) => job && ACTIVE.includes(job.status)))
const publishActive = computed(() => Boolean(publishJob.value && PUBLISH_ACTIVE.includes(publishJob.value.status)))
const publishSucceeded = computed(() => publishJob.value?.status === 'succeeded' && Boolean(publishJob.value.url))
const fullBlockHint = computed(() => {
  if (swapActive.value) return '已有换脸作业在运行，请等它结束'
  if (fullSucceeded.value) return '全片换脸已完成；如需更换人物，请新建项目'
  if (!previewSucceeded.value) return '请先完成 3 秒试换并确认效果，再提交全片'
  return ''
})
const composeHint = computed(() => {
  if (!fullSucceeded.value) return '请先生成成功的全片换脸结果'
  if (publishActive.value) return '成片正在合成中，请等它结束'
  return ''
})
const publishText = computed(() => ({ queued: '排队中', running: '合成中', succeeded: '已合成', failed: '合成失败' } as Record<string, string>)[publishJob.value?.status || ''] || '—')
const publishColor = computed(() => ({ queued: 'default', running: 'processing', succeeded: 'success', failed: 'error' } as Record<string, string>)[publishJob.value?.status || ''] || 'default')
const publishPercent = computed(() => publishSucceeded.value ? 100 : Math.max(0, Math.min(100, publishJob.value?.progress?.percent ?? 0)))
const publishProgressStatus = computed((): 'active' | 'exception' | 'success' => publishJob.value?.status === 'failed' ? 'exception' : publishSucceeded.value ? 'success' : 'active')
const publishStageText = computed(() => ({
  queued: '等待开始', validating: '检查全片', concat: '拼接全片', reencode: '重编码',
  voiceover: '处理原声', mux: '封装音视频', storing: '保存成片', succeeded: '合成完成', failed: '合成失败',
}[publishJob.value?.progress?.stage || ''] || publishText.value))

function elapsedText(job: { elapsed_ms: number | null; created_at: string | null }): string {
  if (job.elapsed_ms != null) return fmtElapsed(job.elapsed_ms)
  if (!job.created_at) return '—'
  const started = new Date(job.created_at).getTime()
  return Number.isFinite(started) ? fmtElapsed(Math.max(0, Date.now() - started)) : '—'
}

function jobText(job?: MediaJob | null): string {
  if (!job) return '尚未开始'
  return { queued: '排队中', running: '换脸中', downloading: '转存中', succeeded: '已完成', failed: '失败', cancelled: '已取消', expired: '超时未完成' }[job.status] || job.status
}

function isJobActive(job: MediaJob): boolean {
  return ACTIVE.includes(job.status)
}

function jobColor(job: MediaJob): string {
  return { queued: 'default', running: 'processing', downloading: 'processing', succeeded: 'success', failed: 'error', cancelled: 'warning', expired: 'warning' }[job.status] || 'default'
}

async function render(isPreview: boolean) {
  if (isPreview ? swapActive.value || fullSucceeded.value : Boolean(fullBlockHint.value)) return
  const loading = isPreview ? submittingPreview : submittingFull
  loading.value = true
  try {
    const detail = await videosApi.renderFaceSwap(props.detail.id, isPreview)
    emit('updated', detail)
    message.success(isPreview ? '已开始 3 秒试换' : '已开始生成全片')
  } catch (err) {
    message.error(errorText(err, isPreview ? '试换发起失败' : '全片发起失败'))
  } finally {
    loading.value = false
  }
}

async function cancelJob(jobId: number) {
  try {
    emit('updated', await videosApi.cancelJob(props.detail.id, jobId))
    message.success('已取消换脸作业')
  } catch (err) {
    message.error(errorText(err, '取消失败'))
  }
}

async function compose() {
  if (composeHint.value) return
  composing.value = true
  try {
    emit('updated', await videosApi.compose(props.detail.id, false))
    message.success('已开始合成成片，默认保留原片音轨')
  } catch (err) {
    message.error(errorText(err, '合成发起失败'))
  } finally {
    composing.value = false
  }
}
</script>

<style scoped>
.face-panel { flex: 1; min-height: 0; overflow: auto; padding: 12px 16px 16px; }
.face-notice { margin-bottom: 12px; }
.face-grid { display: grid; grid-template-columns: 1.2fr 1fr 1fr; gap: 12px; }
.face-card { min-width: 0; padding: 12px; border: 1px solid var(--hairline); border-radius: var(--radius-md, 10px); background: var(--surface); }
.face-card-title { margin-bottom: 10px; color: var(--text-3); font-size: var(--fs-xs); font-weight: 600; }
.face-media-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.face-media-grid video, .face-media-grid img { display: block; width: 100%; aspect-ratio: 9 / 16; max-height: 280px; object-fit: cover; border-radius: 8px; background: #000; }
.media-caption { margin-top: 6px; font-size: var(--fs-xs); color: var(--text-3); overflow-wrap: anywhere; }
.media-missing, .result-placeholder { display: flex; align-items: center; justify-content: center; aspect-ratio: 16 / 10; padding: 12px; border-radius: 8px; background: var(--surface-2); color: var(--text-3); font-size: var(--fs-xs); text-align: center; }
.face-facts { display: flex; justify-content: space-between; gap: 8px; margin-top: 12px; font-size: var(--fs-xs); }
.face-facts span { margin-right: 8px; color: var(--text-3); }
.result-video { display: block; width: 100%; max-height: 300px; margin-bottom: 10px; border-radius: 8px; background: #000; }
.swap-job { display: flex; flex-direction: column; gap: 6px; margin: 10px 0; padding: 8px 0; border-top: 1px solid var(--hairline); font-size: var(--fs-xs); }
.job-row { display: flex; justify-content: space-between; gap: 10px; }
.job-error, .cancel-job { margin-top: 4px; }
.publish-card { margin-top: 12px; }
.publish-job { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--hairline); font-size: var(--fs-xs); }
.publish-video { max-width: 360px; }
@media (max-width: 1180px) { .face-grid { grid-template-columns: 1fr; } }
</style>
