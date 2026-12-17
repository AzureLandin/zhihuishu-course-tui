# 智慧树跨平台精简版 TUI（V1.3.0）

基于智慧树自动化核心改造的 **跨平台终端交互版（macOS / Windows / Linux）**：完整保留刷课、刷题、随堂弹题、官方解析入库、掌握度批量补刷、本地 SQLite 题库/知识增强与多通道 AI 解题能力，彻底去除 FastAPI / WebSocket / 静态 Web 前端及系统特定脚本依赖。界面由 **Rich 交互菜单 + 底部 Live 实时状态条 + 滚动彩色日志** 组成，通过 Playwright 直接驱动本机浏览器（默认 `chrome`，也可切换 `msedge` 或 `chromium`）。

## 一、环境要求与安装

- **系统支持**：macOS / Windows 10·11 / Linux
- **Python**：3.10+
- **浏览器**：默认使用本机 **Google Chrome**（Playwright `channel="chrome"`）；也可在配置菜单切换为 `msedge`（Microsoft Edge）或 `chromium`（Playwright 内置 Chromium）。

### macOS / Linux

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python main.py
```

### Windows（PowerShell）

```powershell
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe main.py
```

> `requirements.txt` 仅包含 `playwright`、`pydantic`、`httpx`、`pypdf`、`rich`（无需 `fastapi` / `uvicorn` / `websockets`）。若本机未安装 Chrome，可在配置菜单把浏览器通道改为 `msedge` 或 `chromium`（使用 `chromium` 需先执行 `python -m playwright install chromium`）。

## 二、快速上手

1. 启动后先进入 **`7. 配置与题库`**，填写 LLM API Base URL（默认 `https://api.deepseek.com/v1`）、API Key、Model（默认 `deepseek-flash`）与网络模式，点 `8. 测试解题通道` 验证连通性。
2. 选 **`1. 打开 / 置前 Chrome`**，在弹出的浏览器窗口中登录智慧树并进入课程学习页、答题页或掌握度总览页。
3. 回到终端按菜单编号执行刷课、单卷刷题、批量刷掌握度或解析入库。

## 三、主菜单功能

| 编号 | 功能 |
|---|---|
| 1 | 打开 / 置前浏览器（持久化配置目录 `data/browser-profile`） |
| 2 | 刷新识别当前页面（自动识别普通课 / 共享课 / 融合课 / 答题页 / 解析页 / 总览页） |
| 3 | 开始刷课（自动跳过选学资源，可选覆盖静音 / 随堂弹题开关） |
| 4 | 当前卷全自动刷题（可选开启提交前暂停人工复核） |
| 5 | 按总览/目录批量刷掌握度（可设定目标掌握度 `%` 与单节最多重试次数） |
| 6 | 仅采集当前解析页入库（读取官方答案与解析存入本地 `data/zhs.db`） |
| 7 | 配置与题库（Base URL / Key / Model / 推理深度 / 网络代理 / 浏览器 channel / 测试解题 / 查看题库统计） |
| 8 | 关闭浏览器 |
| 0 | 退出 |

## 四、运行中界面与快捷键

- **上方**：滚动打印彩色日志（`[INFO]` / `[WARN]` / `[ERROR]` / `[HUMAN]` / `[SUCCESS]`），支持直接划词复制，并同步写入 `logs/app.log`（自动脱敏、5MB 轮转）。
- **下方**：`rich.Live` 实时刷新当前状态（`RUNNING_COURSE` / `RUNNING_QUIZ` / `RUNNING_MASTERY` / `PAUSED` / `WAITING_HUMAN`）、小节/视频或题号进度与快捷键提示。
- **快捷键**（POSIX 下使用 `termios` + `select`，Windows 下使用 `msvcrt`，退出时自动恢复终端状态）：
  - `p`：暂停 / 恢复
  - `s`：停止当前任务
  - `Enter` 或 `r`：在 `WAITING_HUMAN`（验证码、登录失效、提交前人工复核等）时确认人工处理完成并继续
  - `Ctrl+C`：终止当前任务并返回主菜单

## 五、核心模块说明

- **刷课引擎**：[app/course_engine.py](app/course_engine.py)（普通智慧课 & 智慧慕课共享课）、[app/fusion_course.py](app/fusion_course.py)（融合课）、[app/popup_quiz.py](app/popup_quiz.py)（AI 随堂弹题）、[app/browser_security.py](app/browser_security.py)（安全校验探测）。
- **刷题与入库**：[app/quiz_engine.py](app/quiz_engine.py)（单卷作答与答题卡/单题兜底校验）、[app/mastery_engine.py](app/mastery_engine.py)（总览页/目录批量补刷与多模块 Tab 自动滚动重试）、[app/shared_mastery.py](app/shared_mastery.py)、[app/fusion_mastery.py](app/fusion_mastery.py)、[app/review_harvester.py](app/review_harvester.py)。
- **解题与题库**：[app/solver.py](app/solver.py)（本地题库优先 + OpenAI 兼容 API / 本机 Agent CLI）、[app/db.py](app/db.py)（SQLite + FTS5）、[app/knowledge.py](app/knowledge.py)、[app/vision.py](app/vision.py)。
- **浏览器与网络**：[app/browser.py](app/browser.py)、[app/direct_proxy.py](app/direct_proxy.py)（VPN Fake-IP 场景内置 DoH 转发）、[app/config.py](app/config.py)、[app/events.py](app/events.py)、[app/state.py](app/state.py)。

## 六、离线验证

```bash
.venv/bin/python -m compileall -q app main.py tui.py tests
.venv/bin/python -m unittest discover -s tests -v
```
