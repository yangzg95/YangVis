/**
 * 模型配置域：chat / embedding / image / video / tts 五种用途的模型条目、默认位、
 * 连通性测试与整体就绪状态。
 * TestResult 是通用的「测一下通不通」返回，ops.ts 的测试连接与测试库借用它。
 */
import { request } from './http'

// ---- 设置 ------------------------------------------------------------------

/**
 * 用途分开独立配置：image / video 走火山方舟自己的媒体端点；tts 走方舟 OpenAI 兼容
 * 的 /audio/speech。凭证形状一模一样（base_url + model + api_key），复用同一张表。
 */
export type ModelPurpose = 'chat' | 'embedding' | 'image' | 'video' | 'tts' | 'face_swap'

/** 思维链：auto 上游发了才展示；on 带额外参数并要求展示；off 一律不展示。 */
export type ReasoningMode = 'auto' | 'on' | 'off'

export interface ModelConfig {
  id: number
  purpose: ModelPurpose
  title: string
  model_name: string
  base_url: string
  /** 掩码形式（sk-****abcd）；原样提交回来不会改动已保存的密钥。 */
  api_key: string
  api_key_error?: string | null
  remark?: string | null
  is_default: boolean
  vector_size?: number | null
  reasoning_mode?: ReasoningMode
  /** 仅 reasoning_mode=on 生效：原样并入请求体的私有参数。 */
  request_extra?: Record<string, unknown> | null
  /** 0-100 整数，调用时 /100；模型级硬约束，设了就盖过智能体；null=不设限，由智能体决定。 */
  temperature?: number | null
  /** 该模型是否接受图片输入；对话页据此决定能不能发图片。 */
  supports_vision: boolean
  last_tested_at?: string | null
  last_test_ok: boolean
  last_test_error?: string | null
  created_at: string
  updated_at: string
}

export interface ModelConfigPayload {
  purpose: ModelPurpose
  title: string
  model_name: string
  base_url: string
  api_key?: string
  remark?: string | null
  reasoning_mode?: ReasoningMode
  /** null = 清空；未传 = 保持原值。 */
  request_extra?: Record<string, unknown> | null
  /** 0-100 整数；模型级硬约束，设了就盖过智能体；null=不设限（由智能体决定）。 */
  temperature?: number | null
  /** 仅对话模型有意义：服务商文档确认支持图片输入时勾选。 */
  supports_vision?: boolean
}

export interface TestResult {
  success: boolean
  message: string
  vector_size?: number | null
}

export interface PurposeStatus {
  ready: boolean
  model: string | null
  config_id: number | null
  supports_vision?: boolean
}

export interface ReadinessStatus {
  chat: PurposeStatus
  embedding: PurposeStatus
  /** 短视频的两类生成模型分开报：「只配了出图、没配出片」是完全可能的状态。 */
  image: PurposeStatus
  video: PurposeStatus
  /** 配音是可选能力，不参与短视频页面准入，只在工作台的配音开关处给提示。 */
  tts: PurposeStatus
  /** 原片换脸是独立 HTTP 服务；模板重制直接复用视频模型，不依赖换脸配置。 */
  face_swap: PurposeStatus
  kb: {
    status: string
    doc_count: number
    chunk_count: number
    model_mismatch: boolean
  }
}

export const settingsApi = {
  listModels: (purpose?: ModelPurpose) =>
    request<{ items: ModelConfig[]; total: number }>({
      url: '/settings/models',
      params: purpose ? { purpose } : undefined,
    }),
  createModel: (payload: ModelConfigPayload) =>
    request<ModelConfig>({ url: '/settings/models', method: 'POST', data: payload }),
  updateModel: (id: number, payload: Partial<ModelConfigPayload>) =>
    request<ModelConfig>({ url: `/settings/models/${id}`, method: 'PUT', data: payload }),
  deleteModel: (id: number) =>
    request<null>({ url: `/settings/models/${id}`, method: 'DELETE' }),
  setDefault: (id: number) =>
    request<ModelConfig>({ url: `/settings/models/${id}/default`, method: 'POST' }),
  testModel: (id: number) =>
    request<TestResult>({
      url: `/settings/models/${id}/test`,
      method: 'POST',
      // 探测远端服务商可能很慢，全局的 30 秒太紧了。
      timeout: 60000,
      skipErrorToast: true,
    }),
  status: () => request<ReadinessStatus>({ url: '/settings/models/status' }),
}
