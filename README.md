# Web2Pc-Harness (`web2pc-harness`) v2.0
### Gemini Harness Orchestrator —— 单会话多派发并行 Web + 本地主从编排 MCP 服务

> **语言 / Language：** 简体中文 | [English](README.en.md)

> ### 🔗 双独立项目导航（物理分立 · 职责不同 · 共用同一份前端油猴桥）
> 本项目与姐妹单兵底座通过浏览器端的统一油猴脚本 **`Gemini Local MCP Bridge`** 按槽位一键秒切（并支持按会话记忆槽位），但**两个后端服务物理分立、端口与子域名各自独立、绝不做工具面融合**（既从物理上根治 Web 主控越俎代庖亲自改代码，又彻底规避云端 MCP 网关缓存同一端点历史工具列表造成的串扰）：
> - 🎯 **主从编排调度台（本仓库，默认 `:15673`）**：[**`recomvery566j/web2pc-harness`**](https://github.com/recomvery566j/web2pc-harness) —— Web 端 Gemini 担任只读侦察、DAG 并发拆单派发与客观增量 Diff 验收的 **Architect（主控）**；本地异构 Harness（DSH / Antigravity / Claude Code / Codex / OpenCode / 任意 GUI 或 CLI Agent）担任并行施工与自测汇报的 **Worker（从端）**。
> - 🛠 **单兵工作台底座（姐妹仓，默认 `:15672`）**：[**`recomvery566j/Gemini-Windows-Mcp`**](https://github.com/recomvery566j/Gemini-Windows-Mcp) —— 适用于需要 Web 端 Gemini 直接读写本地文件、执行 PowerShell / Python / Bash 与收发媒体的单兵直操场景。

---

## 核心架构亮点（v2.0）

- **零第三方强制依赖 + 首次工作区自举向导**：服务端本体纯 Python 3.10+ 标准库实现；首次运行自动弹出置顶 Windows 工作区选择框，将全套运行时源码、配置、技能与测试整理进工作区内的 `Web2Pc-harness\` 子目录（工作区根目录保持洁净；若已置于 `Web2Pc-harness\` 子目录则自动回退至外层干净工作区），并在本地完成高强度鉴权 Token（`pch_...`）派发。
- **单会话多派发真并行 + `depends_on` DAG**：提供 `harness_dispatch_batch` 一键批量原子派单与单发并发派单；无前置依赖的工单立即多路并发执行，带 `depends_on` 的工单进入 `waiting_deps` 并在前置 `done` 瞬间自动解锁接力，前置失败自动级联标记 `skipped_dep_failed`。
- **不相交作用域锁 + 兄弟领地豁免审计 + 安全回滚**：派单时通过乘积自动机精确拦截 Glob 重叠的 `scope_files`；`harness_audit` 自动豁免同批次/并发兄弟工单的合法修改（零越界误报），`harness_resolve(decision="abort", rollback=true)` 自动避开兄弟领地无损回滚。
- **Batch Barrier 合批防刷屏唤醒 + 跨设备手机同步**：同批次多路从端陆续完工时静默蓄水（油猴浮标实时显示 `⚡ 批次进度 2/3`），全员落定后仅向 Gemini Web 发送 **唯一 1 条合并验收提示**（`awaiting_approval` 高危审批单毫秒级穿透屏障即时唤醒）；若人在外面用手机在同一会话远程派单，家里浏览器的油猴会自动刷新拉齐最新对话树后再填入汇报发送。
- **SQLite WAL 单一事实源 + 实时流式日志 + 8 类精准归因**：内置 `.harness/harness.db`（WAL 并发安全 + 旧版目录工单自动无感迁移）、`after_log_id` 增量日志流、8 类根因归因与值级敏感凭据脱敏（不误杀 `max_tokens`）。
- **四轨自适应驱动 + 多从端 Roster + 按需深探活**：内置 `host_bridge`（L3+ 活窗内鬼）、`acp_stdio`（L3 标准 ACP 协议）、`spawn_cli`（L2 受控子进程）、`mailbox_wait`（L1 零侵入驻守保底）四条轨道；支持多具名 Worker 并发配额、被动只读展示从端模型，以及 `harness_bootstrap(deep_probe=true)` 按需真探活。

---

## 1. 快速开始（连接 Google 服务前必做）

要求：**Windows 10 / 11** + **Python 3.10+**（纯标准库，解压即跑）。

### 第一步：首次初始化工作区 + 本地派发鉴权 Token

仓库内的 `config.json` 默认不包含任何本地路径或 Token。直接**双击 `server.py`（或在终端执行 `python server.py`）进入交互向导**，也可使用命令行显式初始化：

```powershell
python server.py --issue-token --public-url "https://你的公网域名:15673"
```

（仅本机调试可省略 `--public-url`；若经反向代理或 Cloudflare Tunnel 暴露给 Google Gemini 自定义 MCP，请配置独立于单兵 `:15672` 的子域名或端口，并填入 `oauth.public_base_url`。）

首次向导会按顺序完成两步：
1. **选择并初始化工作区**：弹出置顶 Windows 文件夹选择框（点「取消」即安全退出，绝不私自建桌面目录；若你已将代码放在 `<你的工作区>\Web2Pc-harness\` 子目录下，会自动将外层 `<你的工作区>` 识别为干净工作区，也可用 `--workspace "<路径>"` 指定）。
2. **派发本地鉴权 Token**：生成 `pch_...` 强随机本地 Token，写入 `<你的工作区>\Web2Pc-harness\config.json` 并明文打印一次；回车确认后直接启动 `:15673` 服务。

常用维护参数：
- 查看脱敏 Token 状态：`python server.py --token-status`
- 轮换 Token 并吊销旧 OAuth 会话：`python server.py --rotate-token`
- 外网双栈（IPv6 + IPv4）TCP 可达性自检：`python server.py --check-public-url`

### 第二步：放行 Windows 入站防火墙（跨主机反代必做）

若反向代理运行在路由器 / NAS / 另一台主机并转发到本机 `:15673`，请以**管理员身份**打开 PowerShell 放行端口：

```powershell
powershell -ExecutionPolicy Bypass -File ".\admin\add-firewall.ps1"
# 如反代来自跨网段特定 IP：
# powershell -ExecutionPolicy Bypass -File ".\admin\add-firewall.ps1" -Port 15673 -RemoteAddress "<反代主机IP>"
```

### 第三步：启动服务并安装共用油猴桥 `Gemini Local MCP Bridge`

```powershell
python "<你的工作区>\Web2Pc-harness\server.py"
```

服务启动后，在浏览器访问向导打印的安装链接（自动注入主从槽位地址与 Token，并保留已有单兵 `:15672` 配置）：

```text
http://127.0.0.1:15673/bridge/gemini-local-mcp-bridge.user.js?token=<你的_pch_token>
```

> ⚠️ **只需安装这一份油猴脚本**（若之前装过旧版单槽位油猴脚本请停用或覆盖升级，避免双脚本抢页面监听）。点击页面右下角浮标即可在 **`🛠 Gemini-Windows-Mcp 单兵台 (:15672)`** 与 **`🎯 Web2Pc-Harness 主从台 (:15673)`** 之间一键秒切。

---

## 2. 本地从端自主开后门 & 标准防呆 Skill

- **🔑 让任意本地 Harness 给自己开通「无人值守后门」**：  
  打开你常用的本地 Harness（Antigravity / DSH NEXT / Claude Code / Codex / OpenCode / Cursor 等），让其中的 Agent 阅读 [`HARNESS_BACKDOOR_ONBOARDING.md`](./HARNESS_BACKDOOR_ONBOARDING.md)。它会自动侦察宿主环境、对接 `:15673` 的四大标准插座、消除桌面确认弹窗并跑完真火自检。
- **📦 从端六步防呆标准 Skill（含中英文触发词）**：  
  [`skills/pc-harness-worker/SKILL.md`](./skills/pc-harness-worker/SKILL.md)（同内容快捷副本：[`WORKER_BLUEPRINT.md`](./WORKER_BLUEPRINT.md)），可拷入各家 Harness 的 `skills/` 目录自动触发加载。

---

## 3. 四条本地从端轨道（逐级保底）

在 Gemini Web 主控会话调用 `harness_bootstrap()` 即可 0-Token 探测当前就绪挡位（需验证上游凭据与配额时传 `deep_probe=true`）：

1. **Track A · `host_bridge`（`L3+` 活窗内鬼直控轨）**：发现 `~/.dsh/mcp-bridge.json` 或自定义宿主 Sidecar，直接向桌面活会话收发轮次并按 `tag` 续接上下文。
2. **Track B · `acp_stdio`（`L3` 跨平台标准 ACP 协议主力轨）**：在 `<工作区>/.harness/worker_profile.json` 配置 `["dsh", "--profile", "acp"]`、`acpx`、`agy_acp_server`、`codex-acp` 等，原生支持 `session/load` 返工续聊与 `session/request_permission` 远端审批桥接。
3. **Track C · `spawn_cli`（`L2` 无头受控子进程轨）**：`shell=false` 参数数组、环境变量净化、空闲/总时长双看门狗、Windows 进程树连根清理与退出防漏报兜底。
4. **Track D · `mailbox_wait`（`L1` 零侵入 100% 通用驻守保底轨）**：在任意 GUI / TUI Agent 窗口执行 `python "<你的工作区>\Web2Pc-harness\worker_ctl.py" wait` 零 Token 阻塞领单，完工执行 `worker_ctl.py report` 唤醒网页验收。

---

## 4. 运行全套单元与并发 DAG 端到端测试

```powershell
python -m unittest discover -s "<你的工作区>\Web2Pc-harness\tests" -v
node --check "<你的工作区>\Web2Pc-harness\userscript\gemini-local-mcp-bridge.user.js"
```

---

## 许可证

本项目采用 [MIT 许可证](LICENSE) 发布，可自由使用、修改、分发与商用，请保留版权与许可声明。

Copyright (c) 2026 recomvery566j
