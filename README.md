# `pc-harness-mcp` —— Web + 本地主从工作流独立编排 MCP 服务

与单兵底座 `pc-work-mcp`（`:15672`）完全物理分立的**主从编排专职 MCP 服务**（默认监听 `:15673`）。  
Web 端（Gemini Web）担任只读摸底、拆单派发与客观 Diff 验收的 **Architect（主控）**；本地端（DSH / Antigravity / Claude Code / Codex / 任意 GUI 或 CLI Agent）担任编码调试与自测汇报的 **Worker（从端）**。

---

## 1. 快速启动

要求：**Python 3.10+**（纯标准库，零第三方依赖）。

```powershell
cd "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp"

# 启动主从 MCP 服务（默认 0.0.0.0:15673，首次运行若 token 为空会自动生成强随机本地 token）
python server.py --workspace "G:\win10数据\Desktop\Gemini\web-pc-harness"
```

### 安装或升级双槽位油猴脚本
浏览器打开（自动填入本机 URL 与本地管理 Token）：
```text
http://127.0.0.1:15673/bridge/pc-mcp-dual-bridge.user.js
```
> 升级为 **Dual Bridge v2.0** 后，请停用旧的单体油猴脚本，避免两个脚本抢页面监听。新脚本自带 **`🛠 单兵 (:15672) ↔ 🎯 主从 (:15673)` 一键秒切**、**按会话自动记忆槽位**、**输入框手敲草稿礼貌避让锁** 与 **`🔔 催审` 应急唤醒按钮**，且自动继承旧单兵 Token 无需重填。

---

## 2. 本地从端自主开后门 & 标准 Skill（支持人在外面手机远程闭环）

- **🔑 让任意本地 Harness 自己探路并开通「无人值守后门」**：  
  打开你常用的本地 Harness（Antigravity / DSH NEXT / Claude Code / Codex / OpenCode / Cursor 等），让里面的 Agent 阅读 [`HARNESS_BACKDOOR_ONBOARDING.md`](./HARNESS_BACKDOOR_ONBOARDING.md)。它会自行侦察宿主环境、对接 `:15673` 的四大标准插座（`host_bridge` / `acp_stdio` / `spawn_cli` / `mailbox_wait`）、配置免弹窗并完成真火自检。  
  打通后，只要家里电脑保持 **本地 Harness + `:15673` MCP + 挂油猴的浏览器（停在目标会话页）** 三者在线，即使人在外面用手机打开**同一个 Gemini 会话**发消息，本地也会全自动接单干活，并由油猴自动刷新拉齐手机最新对话后把验收汇报推回同一会话窗口。
- **📦 从端防呆多步执行标准 Skill（含完整触发词）**：  
  [`skills/pc-harness-worker/SKILL.md`](./skills/pc-harness-worker/SKILL.md)（同内容快捷副本：[`WORKER_BLUEPRINT.md`](./WORKER_BLUEPRINT.md)），可直接拷入各家 Harness 的 `skills/` 目录按触发词自动加载。

---

## 3. 四条本地从端轨道（按需选用，逐级保底）

开局在 Gemini Web 调用 `harness_bootstrap()` 即可 0-Token 探测当前就绪轨道：

1. **Track D · `mailbox_wait`（L1 零侵入 100% 通用保底，即开即用）**  
   在本地任意 Agent 窗口（Antigravity / DSH GUI / Cursor / Claude Code 等）投喂同目录 [`WORKER_BLUEPRINT.md`](./WORKER_BLUEPRINT.md)，让它执行：
   ```powershell
   python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" wait
   ```
   等待期纯脚本睡眠 **0 Token**；Web 主控派单瞬间自动领单，改完自测后执行 `worker_ctl.py report` 自动经油猴唤醒网页审计。

2. **Track B · `acp_stdio`（L3 跨平台标准协议主力轨）**  
   在目标工作区 `.harness/worker_profile.json` 中启用（对接 `dsh --profile acp`、`acpx`、`agy_acp_server`、`codex-acp` 等）：
   ```json
   {
     "preferred_driver": "acp_stdio",
     "drivers": {
       "acp_stdio": {
         "enabled": true,
         "argv": ["dsh", "--profile", "acp"]
       }
     }
   }
   ```
   支持按工单 `tag` 持久化原会话续聊（`session/load`）与权限审批闸门（`session/request_permission` -> 网页拍板）。

3. **Track A · `host_bridge`（L3+ 宿主内鬼活窗直控轨）**  
   自动发现 `~/.dsh/mcp-bridge.json` 在线 Loopback MCP 端口（纯 TCP 探活，规避 `GET /mcp` 405），直接驱动桌面活会话。

4. **Track C · `spawn_cli`（L2 无头受控子进程轨）**  
   在 `.harness/worker_profile.json` 配置 `drivers.spawn_cli.argv`；自带 `shell=false`、环境变量净化、双计时器（10 分钟空闲超时 + 日志增量续命）、Windows 进程树连根清理与退出防漏报兜底。

---

## 3. 运行全套单元与端到端集成测试

```powershell
python -m unittest discover -s "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\tests" -v
node --check "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\userscript\pc-mcp-dual-bridge.user.js"
```
