# 解题通道与模型填写小说明书（SOLVER_GUIDE）

> 本工具支持 **「本地 SQLite 题库优先 → 兜底 AI 解题」**。当题库为空或未命中时，可在「配置与题库」自由切换 **OpenAI 兼容 API** 或 **本机 Agent 预设**，且解题网络与智慧树 Chrome / 浏览器 的国内直连完全隔离。

---

## 一、快速选型建议

| 场景 | 推荐通道 | 速度 | 费用/额度 |
|---|---|---|---|
| **最推荐（批量刷题最稳最快）** | API：DeepSeek 或 智谱 GLM | 1~3 秒/题 | 极低（GLM-4.5-Flash 几乎免费，DeepSeek 几分钱一卷） |
| **不想另买 API Key（免 Key 直用）** | Agent：`Antigravity CLI (agy)` | ~13 秒/题 | 使用你现有的 Antigravity Pro 额度 |
| **备用免 Key 方案** | Agent：`Codex CLI` | ~25~30 秒/题 | 使用你现有的 Codex Plus 额度（已自动低推理省额度） |

---

## 二、方式 A：接入 OpenAI 兼容 API（DeepSeek / GLM / Qwen / Kimi 等）

在 TUI **「7. 配置与题库」** 中选择 **7. 修改解题通道** 为 `llm_api`，再按下面表格分别修改 Base URL / API Key / Model / 推理深度 / 网络模式（设置会自动保存）：

| 供应商 | API Base URL | 推荐 Model（模型 ID） | 解题网络模式 |
|---|---|---|---|
| **DeepSeek 官方（实测 /models）** | `https://api.deepseek.com/v1` | `deepseek-flash`（3~4 秒且带深度思考，**强烈推荐**）或 `deepseek-v4-pro`（旗舰深度推理） | **强制直连** |
| **智谱 GLM** | `https://open.bigmodel.cn/api/paas/v4` | `glm-5.3-flash`（高速高性价比）或 `glm-4-plus` | **强制直连** |
| **阿里通义千问 Qwen** | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` 或 `qwen-turbo` | **强制直连** |
| **月之暗面 Kimi** | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` | **强制直连** |
| **硅基流动 SiliconFlow** | `https://api.siliconflow.cn/v1` | `deepseek-ai/DeepSeek-V3` 或 `Qwen/Qwen2.5-72B-Instruct` | **强制直连** |
| **OpenAI 官方** | `https://api.openai.com/v1` | `gpt-4o-mini` | **继承系统代理** |

> 提示：只要服务商提供 OpenAI 兼容的 `/chat/completions` 接口，选「自定义 OpenAI 兼容接口」填好 Base URL + Model + API Key 即可使用。

---

## 三、方式 B：接入本机 Agent（免 API Key 或走本地工作流）

在 TUI **「7. 配置与题库」** 中把解题通道改为 `agent`，再编辑配置文件或扩展菜单选择对应 Agent 预设：

### 1. `Antigravity CLI (agy)` — **本机已安装且实测最快（推荐）**
- **可执行路径**：`agy`（已默认填好）
- **模型怎么填**（可在 `data/config.json` 的 `solver.agent` 中填写）：
  - `gemini-4-hydrogen-low`：**默认推荐**，速度快（~13s）、最省额度
  - `gemini-4-carbon-low`：均衡轻量
  - `gemini-4-neon-low`：偏难工科题可用
  - `claude-sonnet-5-5-low`：Claude Sonnet 轻量档
- **网络模式**：选 **继承系统代理**（自动通过本机 VPN/TUN 访问，不影响 Chrome / 浏览器直连智慧树）。

### 2. `Codex CLI` — **本机已安装且实测通过**
- **可执行路径**：`codex`（已默认填好）
- **模型怎么填**：留空即用默认 `gpt-6.2-sol`（后端已自动附带 `--ignore-user-config` 跳过 MCP 启动 + `low` 推理省额度）。
- **网络模式**：选 **继承系统代理**，超时建议保留 `120` 秒。

### 3. `DeepSeek Harness (dsh headless)` — **本机已检测到 `dsh.cmd`**
- **命令路径**：`dsh`（已默认填好）
- **前置要求**：需先在 DeepSeek Harness 客户端的 **Models** 页面配置好你的模型 API Key（否则 `dsh headless` 会提示 `MISSING_CREDENTIAL`）。
- **网络模式**：若配的是 DeepSeek 国内官方 Key 选 **强制直连**；配海外模型选 **继承系统代理**。

### 4. 关于 `ZCode`
- 经本机实测核查，`ZCode.exe` 目前为桌面图形客户端，暂未提供类似 `agy -p` / `codex exec` / `dsh headless` 的独立无头命令行接口。
- 如果你想用 ZCode 同款的国产大模型（如智谱 GLM、DeepSeek 等）刷题，直接使用上方 **方式 A（API 预设）** 速度更快、更省资源。

### 5. `HTTP Webhook Agent` / `自定义本地命令`
- **Webhook**：填任意接收 `POST {"question": ..., "prompt": ...}` 并返回 `{"answers": [...], "reasoning": "..."}` 的本地或远程接口。
- **自定义命令**：命令从 `stdin` 读入题目 JSON，从 `stdout` 打印包含 `{"answers": [...]}` 的 JSON 即可接入任何自研脚本。

---

## 四、配置完如何一键验证？
1. 在 **「7. 配置与题库」** 菜单中保存各项设置；
2. 选择 **8. 测试解题通道**；
3. 日志打印 `解题通道测试通过：...` 即表示配置成功，可以直接开始全自动刷题！
