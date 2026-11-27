# MCP 集成端点（外部 agent 直存短视频分镜）

把短视频分镜的读写能力以 **MCP streamable-http server** 的形式暴露给外部 AI agent
（Claude Code、Cursor 等）：agent 在别处生成好分镜后，直接调工具存进 yangvis 库，
不必再走页面手工粘贴。方向与「设置 → MCP 服务」相反——那个页面是 yangvis 作为
**客户端**去连外部工具，本端点是 yangvis 自己当 **server**。

## 用户可见行为

- 默认关闭：没配 `MCP_SERVER_TOKEN` 时 `/api/mcp-integration` 路径整体不存在
  （mount 都不执行），扫描不到端点，也没有裸奔的写入面。
- 配好令牌并重启后，外部 MCP 客户端用以下地址接入：

  ```
  https://<站点域名>/api/mcp-integration/mcp
  Authorization: Bearer <MCP_SERVER_TOKEN>
  ```

  传输为 stateless streamable-http、纯 JSON 响应，不依赖 SSE 长连接与 session 亲和，
  单 worker 部署与服务重启都不会让客户端手里的会话 id 失效。
- 工具以 `MCP_SERVER_OWNER_ID` 绑定的固定账号身份读写，所有数据落在该账号的项目里，
  与页面登录账号同一套 owner 隔离；绑定账号不存在或被禁用时端点不挂载。
- 四个工具（input schema 内嵌分镜契约，agent 只看 schema 就能写出合格分镜）：

| 工具 | 作用 |
| --- | --- |
| `list_video_projects(keyword?, limit?)` | 列项目（id/标题/平台/角色组），查 project_id |
| `get_storyboard(project_id)` | 回读完整分镜（两套提示词、scene_key、素材引用），改稿前先读 |
| `save_storyboard(project_id, shots[])` | **整包保存**：数组即全量镜头，不在数组里的旧镜头删除，时间轴按顺序重算；只写文本，不触发任何模型调用 |
| `create_video_project(idea, title?, platform?, duration_s?, character_ids?, shots?)` | 建项目，可选随项目直接写分镜；带 shots 时不建 workflow_run、不产生对话计费 |

业务失败（项目不存在、参数越界等）不抛 JSON-RPC 错误，统一回
`{"ok": false, "message": "中文原因"}`，agent 读后可自行改参数重试。

## 分镜契约（写在工具 schema 的 Field 描述里）

- 单镜 4–15 秒整数，优先 4–8 秒短镜；中文口播约 4.5 字/秒，`dialogue` 字数
  ≈ `duration_s × 4.5`，纯空镜台词留空、4–6 秒即可；
- 角色对话每行以「角色名：台词」开头（角色名须与项目角色组逐字一致），同镜多人
  对话每行一轮，TTS 按角色专属音色逐轮合成；不带前缀的行按旁白处理，`旁白：` 也识别；
- `scene_key` 4–12 字只写地点，相邻同场景字符串必须**完全相同**（链式衔接靠它）；
- 同一角色的 `image_prompt` 人物锚点跨镜原样复用；提示词不写画幅/分辨率参数，
  不出现工牌、姓名牌、品牌 logo（方舟隐私审核会拒）；
- 无台词镜头在 `video_prompt` 写明「人物不说话，嘴唇保持闭合」，防模型凭空对口型；
- 镜头上限 12（与 `VIDEO_MAX_SHOTS` 同闸门），`gen_mode` 只收
  `first_frame` / `reference` / `t2v`；字段可空，不传或给 `null` 时走项目智能
  默认——角色组全员配了方舟人像素材则落 `reference`，否则落 `first_frame`。

## 关键取舍

### 为什么用静态 Bearer 而不是登录 JWT

MCP 客户端是程序化接入，配置写一次长期生效；用户 JWT 12 小时过期，写进长期配置
必然失效。静态令牌与 App 通知（`NOTIFY_APP_TOKEN`）同一模式：环境变量保存、
恒定时间比较（`secrets.compare_digest`）、绑定单一 owner，轮换只需改环境变量重启。
令牌不进数据库、不进响应体。

### 为什么工具用扁平参数而不是整个 pydantic 模型

FastMCP 对模型类型参数会多包一层 `{"payload": {...}}`，外部 agent 容易漏包；
扁平函数签名生成的 input schema 顶层就是业务字段，嵌套模型（`shots[]` 的元素）
仍由 pydantic 逐元素校验，`ge/le/max_length` 约束照常生效。

### 为什么 create 带分镜时不触发内置工作流

页面上的 `POST /office/videos` 会自动跑 video-script-generation（两阶段对话调用）。
MCP 的场景是 agent 已经带了成品分镜，再跑一遍工作流既白烧 token，又会在项目上
留一条永远没人驱动的 pending `workflow_run`，让工作台一直显示「生成中」。因此
`VideoService.create_project` 新增 `start_run` 开关（默认 `True`，页面行为零变化），
MCP 路径传 `False`，只落项目行与镜头行。

### DNS rebinding 防护与 Host 白名单

mcp 1.30 的 streamable-http 默认开启 Host/Origin 校验且白名单空即全拒（421）。
`MCP_SERVER_ALLOWED_HOSTS` 为逗号分隔白名单，支持 `域名:*` 通配端口；**留空时
常驻回环地址**（localhost / 127.0.0.1 / [::1]），经域名或反代暴露时必须把对外
Host 显式加进来。

## 实现结构

| 位置 | 职责 |
| --- | --- |
| `app/services/mcp_integration/schemas.py` | 工具入参模型，Field 描述即分镜契约 |
| `app/services/mcp_integration/service.py` | 不依赖 MCP SDK 的核心逻辑：owner 绑定、VideoService 复用、统一 `{ok,message,data}` 信封 |
| `app/services/mcp_integration/middleware.py` | 纯 ASGI 静态 Bearer 鉴权（`compare_digest`，非 HTTP 事件放行） |
| `app/services/mcp_integration/server.py` | FastMCP 工厂：4 个工具薄封装、stateless/json_response、Host 白名单 |
| `app/main.py` | 条件挂载到 `/api/mcp-integration`（子应用内路由为 `/mcp`） |
| `app/services/videos/service.py` | `create_project(start_run=False)` 开关，默认行为不变 |
| `app/config.py` | `MCP_SERVER_TOKEN` / `MCP_SERVER_OWNER_ID` / `MCP_SERVER_ALLOWED_HOSTS` |
| `tests/test_mcp_integration.py` | owner 解析、四工具业务、整包替换语义、无 workflow_run 残档、Bearer 401、挂载开关、JSON-RPC 协议冒烟 |

零 DDL、零新依赖（FastMCP 随既有 `mcp==1.30.0` 可用）。

## 客户端配置示例

Claude Code（`.mcp.json` 或设置页的 streamable-http 类型）：

```json
{
  "mcpServers": {
    "yangvis-video": {
      "type": "streamable-http",
      "url": "https://yangvis.nanwa.xyz/api/mcp-integration/mcp",
      "headers": { "Authorization": "Bearer <MCP_SERVER_TOKEN>" }
    }
  }
}
```

部署侧动作：生成令牌（`python -c "import secrets; print(secrets.token_urlsafe(32))"`），
在部署机 `.env` 配三项变量并重启；nginx 反代需透传 `Authorization` 与 `Host` 头。

## 升级行为

- 新配置项全部有默认值（空/None），不配置时应用行为与升级前完全一致，端点不挂载；
- `create_project` 的新参数带默认值 `True`，既有调用方（页面 router、测试）零改动；
- 测试库由 `create_all` 直接建成新结构，无 schema 变更。
