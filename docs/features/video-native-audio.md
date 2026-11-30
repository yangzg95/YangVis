# 短视频模型原生声音与成片合成

## 适用范围

「片段自带音频」对应 `video_project.params.generate_audio`。开启后，视频模型在生成画面的
同时生成对白、口型或环境声；发布合成保留每镜自己的音轨，不再把所有片段当成无声素材。

本能力只打通**原生音轨的生成结果保留与拼接**。它不会自动改写分镜提示词，也不会默认给
所有项目开启原声。剧情对白需要在 `video_prompt` 中明确写出说话人、具体台词、说话顺序、
闭口角色，以及是否需要旁白/背景音乐；否则模型只能自由发挥声音内容。

模型原声与外部 TTS 是两种人声来源。`generate_audio=True` 时必须先关闭 `tts_enabled`，
否则成片入队直接拒绝，不生成双重人声。TTS 链路见 [video-tts.md](video-tts.md)。

## 用户可见行为

- 「渲染参数 → 片段自带音频」说明原生音画用途及与 TTS 二选一的约束。
- 原生声音项目合成时，作业快照带 `request.native_audio=true`；runner 只认这份快照，
  合成进行中修改项目开关不会改变本次作业。
- 每个参与合成的片段都必须真的有音轨。某个成功片段实际无声时，作业明确失败并指出文件名，
  提示重渲该镜或关闭原生声音；不会悄悄产出半条静音成片。
- 原生声音拼接跳过逐镜淡入淡出和 `zoompan` 缓推。它们只改变画面的表现，但现有无声滤镜图
  同时带 `-an`，不能直接复用到原生音画。
- 多镜统一重编码为 H.264/yuv420p + AAC 128k、44.1 kHz、双声道，镜头顺序与 `sources`
  快照一致。每条片段内部的声音不提前、不后移、不做 `atempo`，保留模型已经生成的口型关系。
- 草稿片跳过缺片段的镜头后，只对实际保留的 `sources` 做音轨探测和拼接。
- 关闭原生声音的普通无声链路、外部 TTS 链路、原片换脸 `preserve_audio` 链路均保持原行为。

## 关键取舍

### 为什么原生声音不做现有转场与运动兜底

现有 `_styled_filter` 只输出视频，再用 J-cut 装配独立 TTS。原生声音已经随每条视频生成，
继续套这条链路会剥掉音轨；如果另做声音偏移或速度调整，也会重新引入用户已经观察到的
口型不同步。原生路径因此优先保证音画关系，不叠加这些后期时序效果。

### 为什么统一重编码，而不是一律 `-c copy`

同型号直拼虽然快，但不同任务的音轨采样率、声道或编码参数并不应靠假设保持一致。统一
AAC/44.1 kHz/双声道避免参数在片中切换，也让失败点集中在一个明确的 FFmpeg 阶段。代价是
每次原生成片要重编码；当前剧情样片只有数镜、十几秒，这个成本低于重新生成镜头。

### 为什么没有逐轮字幕时间轴

外部 TTS 可以从逐轮音频实测时长计算 cue；模型原生声音没有这类逐轮时间戳。现有 SRT/ASS
仍可按整镜导出，但不能宣称是原生对白的逐轮真实对齐。需要精确字幕时应另接 ASR/强制对齐，
不从台词字数反推发音时间。

## 实现结构

| 位置 | 职责 |
| --- | --- |
| `backend/app/services/videos/service.py` | 原生声音与 TTS 的入队互斥；`request.native_audio` 快照 |
| `backend/app/services/publish/runner.py` | 把原生声音快照传给 composer；旧作业缺键时不改变行为 |
| `backend/app/services/publish/composer.py` | `probe_has_audio` 音轨硬门槛；`_concat_native` 保留原声重编码；`compose(native_audio=True)` 分流及与 TTS/换脸互斥 |
| `backend/app/models/schemas.py` | `generate_audio` 与 `tts_enabled` 的用户契约说明 |
| `frontend/src/views/VideoWorkbench.vue` | 「片段自带音频」行为与互斥提示 |
| `backend/tests/test_publish_compose.py` | 快照、runner 透传、AAC 参数、跳过无声滤镜、缺音轨与双重人声回归 |

零 DDL：项目已有 `params.generate_audio`，发布作业复用 JSON `request`，旧作业没有
`native_audio` 键即按原路径处理。

## 验证

- 发布合成测试覆盖原生快照、互斥、runner 透传、保留 AAC、缺音轨报错及旧无声/TTS 回归。
- 真实 FFmpeg 小样使用三条不同画面与正弦音的 MP4，合成后检查 H.264/AAC、44.1 kHz 双声道、
  总时长与 `volumedetect` 非静音电平。
- 同一小样在本机 FFmpeg 8.1.2 和部署用 `imageio-ffmpeg 0.5.1`（FFmpeg 4.2.2）均通过。
- 项目 14 的三条真实原生对白片段已在 FFmpeg 4.2.2 完成本地整片合成：12.223 秒、
  720×1280、AAC 44.1 kHz 双声道、`volumedetect` 平均电平 -27.1 dB；线上网页合成仍需部署。
- 项目 14 的完整三镜原生对白与整片结果记录见
  [video-drama-quality.md](video-drama-quality.md)。台词、音色、口型和接话自然度仍需人工听看，
  音频流存在不代表这些语义自动合格。
