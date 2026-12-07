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
      <a-button type="primary" @click="openCreate">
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
          <div class="cell-title">
            {{ record.title }}
            <a-tag v-if="record.creation_mode !== 'idea'" :color="record.creation_mode === 'face_swap' ? 'magenta' : 'blue'">
              {{ creationModeLabel(record.creation_mode) }}
            </a-tag>
          </div>
          <div class="cell-sub">
            {{ platformText(record.platform) }} · {{ record.shot_count }} 镜 ·
            {{ record.duration_s }} 秒
          </div>
        </template>
        <template v-else-if="column.key === 'script'">
          <a-tag v-if="record.creation_mode === 'face_swap'" color="magenta">原片换脸</a-tag>
          <a-tag v-else-if="record.creation_mode === 'template_remake'" color="blue">直接重制</a-tag>
          <template v-else>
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
              v-if="['idea', 'hotspot_follow'].includes(record.creation_mode)"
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
      :ok-text="createOkText"
      :ok-button-props="{ disabled: Boolean(createReadinessHint) }"
      cancel-text="取消"
      width="640px"
      @ok="onCreate"
    >
      <a-form layout="vertical" class="create-form">
        <a-form-item label="创建方式" required>
          <a-radio-group v-model:value="createModal.creationMode" button-style="solid" @change="onCreationModeChange">
            <a-radio-button value="idea">一句话生成</a-radio-button>
            <a-radio-button value="hotspot_follow">热点跟拍</a-radio-button>
            <a-radio-button value="template_remake">模板重制</a-radio-button>
            <a-radio-button value="face_swap">原片换脸</a-radio-button>
          </a-radio-group>
          <div class="hint">热点跟拍只抽帧拆解题材、冲突与节奏，再用出场人物生成可编辑的原创分镜；模板重制才把原片交给视频模型直接参考。</div>
        </a-form-item>
        <a-alert v-if="createReadinessHint" type="warning" show-icon class="create-readiness" :message="createReadinessHint">
          <template #action><a-button size="small" type="primary" @click="goToSettings">去配置</a-button></template>
        </a-alert>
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
        <template v-if="createModal.creationMode !== 'idea'">
          <a-form-item :label="createModal.creationMode === 'hotspot_follow' ? '热点视频' : '视频模板'" required>
            <a-button block @click="templatePickerOpen = true">
              <VideoCameraOutlined /> {{ selectedTemplate ? selectedTemplate.name : (createModal.creationMode === 'hotspot_follow' ? '从素材库选择或上传热点视频' : '从素材库选择一个视频模板') }}
            </a-button>
            <video v-if="selectedTemplate?.url" :src="selectedTemplate.url" class="create-template-video" controls preload="metadata" muted playsinline />
            <div v-if="createModal.creationMode === 'hotspot_follow'" class="hint">
              源片时长不限：短热点扩写、长热点提炼，最终原创分镜目标为 5-60 秒。只抽取八张带时间戳的画面做视觉结构分析，不转写原片音频，不把热点视频交给 Seedance；平台分享链接请先下载后上传。
            </div>
            <div v-else class="hint">{{ createModal.creationMode === 'face_swap' ? '原片需由本站提供公网地址，供换脸服务拉取；请确保拥有使用权。' : '直接重制支持 4-60 秒模板；超过模型单段上限会自动均衡分段、顺序合成，不生成剧情文本或可编辑分镜。' }}</div>
          </a-form-item>
          <a-form-item :label="createModal.creationMode === 'face_swap' ? '目标人物' : '出场人物'" required>
            <a-button block @click="castPickerOpen = true">
              <TeamOutlined /> {{ targetCastText || (createModal.creationMode === 'face_swap' ? '选择换入脸部的目标人物' : '从人物库选择出场人物') }}
            </a-button>
            <div class="hint">{{ createModal.creationMode === 'face_swap' ? '换脸只使用一个目标人物的清晰形象图。' : createModal.creationMode === 'hotspot_follow' ? '这些原创人物会进入策划与分镜；生成时只使用人物参考图，不沿用热点原片人物。' : '所选人物的形象图会与模板视频一起交给视频模型，用于重新演绎目标人物。' }}</div>
          </a-form-item>
        </template>
        <a-form-item
          v-if="['idea', 'hotspot_follow'].includes(createModal.creationMode)"
          :label="createModal.creationMode === 'hotspot_follow' ? '热点名称 / 剧情说明（可选）' : '想法'"
          :required="createModal.creationMode === 'idea'"
        >
          <a-textarea
            v-model:value="createModal.idea"
            :rows="3"
            :maxlength="4000"
            :placeholder="createModal.creationMode === 'hotspot_follow' ? '例如：参考华强买瓜的热点结构，保留挑瓜质疑与快速问答，改成原创人物和台词' : '一句话说清这条片子要讲什么、给谁看。例如：教普通打工人三步做出老板看得懂的季度复盘'"
          />
          <div v-if="createModal.creationMode === 'hotspot_follow'" class="hint">这里会作为策划主题输入；留空则只根据抽帧和跟拍要求创作，不再把随机文件名当剧情。</div>
        </a-form-item>
        <a-form-item v-if="['idea', 'hotspot_follow'].includes(createModal.creationMode)" label="内容模式">
          <a-radio-group v-model:value="createModal.mode" button-style="solid" size="small" @change="onModeChange">
            <a-radio-button value="standard">单线表达</a-radio-button>
            <a-radio-button value="drama">剧情对手戏</a-radio-button>
          </a-radio-group>
          <div class="hint">剧情模式会围绕人物目标、冲突、转折与结果生成多轮对白，并在分镜里标出所属节拍。</div>
        </a-form-item>
        <a-form-item
          v-if="['idea', 'hotspot_follow'].includes(createModal.creationMode)"
          label="生成粒度"
        >
          <a-radio-group v-model:value="createModal.longTake" button-style="solid" size="small">
            <a-radio-button :value="true">长段多镜（推荐）</a-radio-button>
            <a-radio-button :value="false">逐镜精修</a-radio-button>
          </a-radio-group>
          <div class="hint">
            <template v-if="createModal.longTake">
              30秒以内一段、31-60秒最多两段，模型在段内用时间轴自动切镜，人物与场景更连贯；超过15秒的段落需要 Seedance 2.5。
              <template v-if="createModal.creationMode === 'hotspot_follow'">默认开启原生音画。</template>
            </template>
            <template v-else>
              保留4-15秒逐镜编辑，适合精确重做单个镜头<template v-if="createModal.creationMode === 'hotspot_follow'">，默认开启原生音画</template>。
            </template>
          </div>
        </a-form-item>
        <a-form-item v-if="createModal.creationMode === 'idea'" label="联网查资料">
          <a-switch v-model:checked="createModal.webResearch" />
          <div class="hint">
            开启后先用搜索类 MCP 按你的想法搜一次实时资料，再让策划师据此定卡，适合点名近期热点、新事件的选题；需要先在「模型与集成 → MCP 服务」配好并测通搜索服务，否则创建会被拒绝。
          </div>
        </a-form-item>
        <a-form-item v-if="createModal.creationMode === 'idea'" label="成片目标时长（可选）">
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
        <a-form-item v-if="createModal.creationMode === 'idea'" label="出场角色（可选）">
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
        <a-form-item v-if="createModal.creationMode === 'template_remake'" label="保留 / 改变说明" required>
          <a-textarea
            v-model:value="createModal.requirement"
            :rows="3"
            :maxlength="512"
            placeholder="例如：保留三段式节奏与开场钩子，改变人物和场景，不复制原片字幕与品牌"
          />
          <div class="hint">必填：这是近似重制，不是逐帧换脸；请同时写清保留什么、改变什么。</div>
        </a-form-item>
        <a-form-item v-if="createModal.creationMode === 'hotspot_follow'" label="跟拍要求（可选）">
          <a-textarea
            v-model:value="createModal.requirement"
            :rows="3"
            :maxlength="512"
            placeholder="例如：保留快速冲突和结尾反转，改成办公室场景，用所选角色写原创对白"
          />
          <div class="hint">只借鉴热点结构和节奏，不复刻真实人物、具体台词、品牌、音乐或标志性画面。</div>
        </a-form-item>
        <a-form-item v-else-if="createModal.creationMode === 'idea'" label="补充要求（可选）">
          <a-input
            v-model:value="createModal.requirement"
            :maxlength="512"
            placeholder="例如：前 3 秒给结论，别出现公司名，结尾带一句行动号召"
          />
        </a-form-item>
        <template v-if="createModal.creationMode === 'face_swap'">
          <a-form-item label="换脸强度">
            <a-slider v-model:value="createModal.faceStrength" :min="0.3" :max="1" :step="0.05" :marks="{ 0.3: '0.3', 1: '1.0' }" />
            <div class="hint">当前 {{ createModal.faceStrength.toFixed(2) }}。强度越高，面部特征替换越明显；火山 AI MediaKit 不使用此参数。</div>
          </a-form-item>
          <a-form-item required>
            <a-checkbox v-model:checked="createModal.consentConfirmed">我已获得目标人物本人授权，并拥有模板视频的使用权</a-checkbox>
            <div class="hint">仅用于合法授权内容；换脸不会去除原片水印，也不会改变原片动作与镜头。</div>
          </a-form-item>
          <a-alert type="info" show-icon message="换脸服务配置" description="使用「模型与集成」中用途为「换脸」的配置，支持通用 HTTP 服务与火山 AI MediaKit。火山要求按量付费 AI MediaKit Key，输入会处理为最高 1080P MP4 与 JPEG / PNG 目标图；多人视频可能替换每帧最大的人脸。创建后自动开始 3 秒试换，确认效果后才能生成全片。" />
        </template>
        <template v-if="['idea', 'hotspot_follow'].includes(createModal.creationMode) && createModal.mode === 'drama' && createModal.story">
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

    <MaterialPicker
      v-model:open="templatePickerOpen"
      :selected="createModal.templateMaterialId ? [String(createModal.templateMaterialId)] : []"
      single
      allowed-kind="video"
      @confirm="onPickTemplate"
    />
    <CharacterPicker
      v-model:open="castPickerOpen"
      :selected="createModal.characterIds"
      :max="createModal.creationMode === 'face_swap' ? 1 : MAX_CHARACTERS_PER_PROJECT"
      @confirm="onPickCast"
    />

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
import { LoadingOutlined, PlusOutlined, TeamOutlined, VideoCameraOutlined } from '@ant-design/icons-vue'
import { Button, Empty, message, notification } from 'ant-design-vue'
import {
  charactersApi,
  materialsApi,
  MAX_CHARACTERS_PER_PROJECT,
  settingsApi,
  videosApi,
  type Character,
  type MaterialAsset,
  type MediaCapacityOut,
  type VideoCreationMode,
  type VideoMode,
  type VideoPlatform,
  type VideoProjectItem,
  type VideoProjectStatus,
  type VideoStory,
  type WorkflowRunSubject,
} from '@/api'
import WorkflowRunsDrawer from '@/components/WorkflowRunsDrawer.vue'
import MaterialPicker from '@/components/videos/MaterialPicker.vue'
import CharacterPicker from '@/components/videos/CharacterPicker.vue'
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
const chatSupportsVision = ref(false)
const imageReady = ref(true)
const videoReady = ref(true)
const faceSwapReady = ref(true)
const capacity = ref<MediaCapacityOut | null>(null)
const readinessLoaded = ref(false)
const readinessLoading = ref(false)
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
  creationMode: VideoCreationMode
  templateMaterialId: number | null
  longTake: boolean
  webResearch: boolean
  faceStrength: number
  consentConfirmed: boolean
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
  creationMode: 'idea',
  templateMaterialId: null,
  longTake: true,
  webResearch: false,
  faceStrength: 0.8,
  consentConfirmed: false,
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
const videoTemplates = ref<MaterialAsset[]>([])
const templatePickerOpen = ref(false)
const castPickerOpen = ref(false)
const selectedTemplate = computed(() =>
  videoTemplates.value.find((item) => String(item.id) === String(createModal.templateMaterialId)),
)
const targetCastText = computed(() =>
  createModal.characterIds.map((id) => characters.value.find((item) => String(item.id) === id)?.name || `人物 #${id}`).join('、'),
)
const createOkText = computed(() => ({
  idea: '生成脚本',
  hotspot_follow: '拆解并生成原创分镜',
  template_remake: '创建并直接重制',
  face_swap: '创建并试换',
}[createModal.creationMode]))
const createReadinessHint = computed(() => {
  if (!readinessLoaded.value || readinessLoading.value) return '正在检查模型配置，请稍候'
  const missing: string[] = []
  if (createModal.creationMode === 'idea') {
    if (!chatReady.value) missing.push('对话')
  } else if (createModal.creationMode === 'hotspot_follow') {
    if (!chatReady.value) missing.push('对话')
    if (!chatSupportsVision.value) missing.push('支持图片理解的对话模型')
  } else if (createModal.creationMode === 'template_remake') {
    if (!videoReady.value) missing.push('视频')
    if (!capacity.value?.video_reference_ready) missing.push('公网媒体地址（PUBLIC_MEDIA_BASE_URL）')
  } else {
    if (!faceSwapReady.value) missing.push('换脸')
    if (!capacity.value?.video_reference_ready) missing.push('公网媒体地址（PUBLIC_MEDIA_BASE_URL）')
  }
  return missing.length ? `创建前还缺：${missing.join('、')}。请先到设置页补齐并测试` : ''
})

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
  if (createModal.creationMode === 'face_swap') {
    createModal.characterIds = ids.slice(0, 1)
    return
  }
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

function onCreationModeChange() {
  if (createModal.creationMode === 'face_swap') createModal.characterIds = createModal.characterIds.slice(0, 1)
}

function onPickTemplate(ids: string[]) {
  createModal.templateMaterialId = ids[0] ? Number(ids[0]) : null
  templatePickerOpen.value = false
  void loadVideoTemplates()
}

function onPickCast(ids: string[]) {
  createModal.characterIds = createModal.creationMode === 'face_swap' ? ids.slice(0, 1) : ids.slice(0, MAX_CHARACTERS_PER_PROJECT)
  castPickerOpen.value = false
}

async function loadVideoTemplates() {
  try {
    videoTemplates.value = (await materialsApi.list({ kind: 'video', limit: 200 })).items
  } catch {
    videoTemplates.value = []
  }
}

function openCreate() {
  createModal.open = true
  createModal.submitting = false
  createModal.creationMode = 'idea'
  createModal.templateMaterialId = null
  createModal.longTake = true
  createModal.webResearch = false
  createModal.faceStrength = 0.8
  createModal.consentConfirmed = false
  createModal.idea = ''
  createModal.title = ''
  createModal.platform = 'douyin'
  createModal.durationS = null
  createModal.requirement = ''
  createModal.characterIds = []
  createModal.mode = 'standard'
  createModal.story = null
  void loadCharacters()
  void loadVideoTemplates()
  void loadReadiness()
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
  if (readinessLoading.value) return
  readinessLoading.value = true
  try {
    const [status, mediaCapacity] = await Promise.all([settingsApi.status(), videosApi.capacity()])
    chatReady.value = status.chat.ready
    chatSupportsVision.value = Boolean(status.chat.supports_vision)
    imageReady.value = status.image.ready
    videoReady.value = status.video.ready
    faceSwapReady.value = status.face_swap.ready
    capacity.value = mediaCapacity
  } catch {
    // 新建前置条件不可猜：读不到明确拦住模板/换脸，避免提交后才暴露缺配置。
    chatReady.value = false
    chatSupportsVision.value = false
    imageReady.value = false
    videoReady.value = false
    faceSwapReady.value = false
    capacity.value = null
  } finally {
    readinessLoaded.value = true
    readinessLoading.value = false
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
  if (createReadinessHint.value) {
    message.warning(createReadinessHint.value)
    return
  }
  const isIdea = createModal.creationMode === 'idea'
  const isHotspot = createModal.creationMode === 'hotspot_follow'
  const isStory = isIdea || isHotspot
  const isFaceSwap = createModal.creationMode === 'face_swap'
  if (isIdea && !createModal.idea.trim()) {
    message.warning('请先写一句想法')
    return
  }
  if (createModal.creationMode === 'template_remake' && !createModal.requirement.trim()) {
    message.warning('请写清模板里要保留什么、改变什么')
    return
  }
  if (!isIdea) {
    if (!createModal.templateMaterialId) {
      message.warning('请先选择一个视频模板')
      return
    }
    if (!selectedTemplate.value?.url) {
      message.warning('视频模板文件已丢失或尚未加载，请重新选择')
      return
    }
    if (!createModal.characterIds.length) {
      message.warning(isFaceSwap ? '请选择换入脸部的目标人物' : '请选择出场人物')
      return
    }
  }
  if (isFaceSwap && !createModal.consentConfirmed) {
    message.warning('请确认目标人物本人授权与模板视频使用权')
    return
  }
  if (isStory && createModal.mode === 'drama') {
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
    const created = await videosApi.create({
      creation_mode: createModal.creationMode,
      idea: isStory ? createModal.idea.trim() : '',
      title: createModal.title.trim() || undefined,
      platform: createModal.platform,
      ...(!isIdea
        ? { template_material_id: createModal.templateMaterialId! }
        : {}),
      ...(isStory
        ? {
            ...(isIdea ? { duration_s: createModal.durationS ?? undefined } : {}),
            requirement: createModal.requirement.trim() || undefined,
            character_ids: createModal.characterIds,
            mode: createModal.mode,
            story: createModal.mode === 'drama' ? createModal.story ?? undefined : undefined,
          }
        : {
            character_ids: createModal.characterIds,
            requirement: createModal.creationMode === 'template_remake' ? createModal.requirement.trim() : undefined,
          }),
      ...(isHotspot
        ? {
            params: {
              hotspot_long_take: createModal.longTake,
              generate_audio: true,
              tts_enabled: false,
              chain_clips: false,
            },
          }
        : isIdea
          ? {
              params: {
                long_take: createModal.longTake,
                web_research: createModal.webResearch,
              },
            }
          : {}),
      ...(isFaceSwap
        ? {
            face_swap: {
              character_id: createModal.characterIds[0],
              consent_confirmed: true,
              strength: createModal.faceStrength,
            },
          }
        : {}),
    })
    createModal.open = false
    message.success(
      isFaceSwap
        ? '项目已创建，已自动开始 3 秒试换'
        : isHotspot
          ? '已开始拆解热点并生成原创分镜，原片不会进入视频生成'
          : isIdea
            ? '已开始生成脚本，稍后在工作台里逐镜调整'
            : '已把模板和人物交给视频模型，开始直接重制',
    )
    openWorkbench(created)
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

function creationModeLabel(mode: VideoCreationMode): string {
  return { idea: '一句话生成', hotspot_follow: '热点跟拍', template_remake: '模板重制', face_swap: '原片换脸' }[mode] || mode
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

.create-readiness,
.create-template-video {
  margin-bottom: 14px;
}

.create-template-video {
  display: block;
  width: 100%;
  max-height: 240px;
  margin-top: 8px;
  border-radius: 8px;
  background: #000;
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
