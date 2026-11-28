# 异构本地 Harness 自我侦察与「无人值守后门」开通蓝图
# (`HARNESS_BACKDOOR_ONBOARDING.md`)

> **本文档的阅读对象**：运行在**任意本地 AI Harness 内部**的 Agent（无论你身处 Antigravity、DSH NEXT、Claude Code、Codex CLI、OpenCode、Cursor、Windsurf、Cline 还是其他桌面/终端框架）。
>
> **人类使用方法**：打开你常用的那个本地 Harness，把下面这段话直接发给里面的 Agent：
> ```text
> 请完整阅读 <你的工作区>\Web2Pc-harness\HARNESS_BACKDOOR_ONBOARDING.md，
> 先对你当前所在的本地 Harness 宿主环境做一次自我侦察，选择最稳妥的无人值守后门等级，
> 动手把你自己对接进 :15673 的 Web2Pc-harness（写入 worker_profile.json、装好配套脚本与 Skill），
> 并跑通文档第 4 阶段的真火闭环自检后再向我汇报！
> ```

---

## 0. 你为什么要给自己开这个「后门」？（终极无人值守场景）

主人要实现的是一套 **「人在外面拿手机，家里电脑全自动干活并回传网页端」** 的跨网同步闭环：

```text
[家里电脑常开三件套]
  ① 本地浏览器（开着目标 Gemini 会话窗口 + 挂着 Gemini Local MCP Bridge 油猴切在「🎯 主从」槽位）
  ② 本地 Web2Pc-harness 服务（监听 :15673，经反代/隧道连接 Google Gemini Web）
  ③ 你所在的本地 Harness（已按本文档开通后门并消除本地人工弹窗）

[主人在外面的操作流]
  主人在地铁/餐厅用手机打开【同一个 Gemini 会话】发话
    ──► 云端 Gemini 主控拆单，远程调用家里 :15673 的 `harness_dispatch`
    ──► :15673 通过【你今天开通的后门】直接捅醒家里的你（无需任何人在电脑前敲键盘！）
    ──► 你在本地改代码、跑测试、产出汇报回传 :15673
    ──► :15673 推送唤醒单给家里浏览器的油猴脚本
    ──► 油猴检测到本机网页落后于手机端最新对话，自动刷新同步最新轮次后填入汇报并点击发送
    ──► 云端 Gemini 主控自动执行 `harness_audit_diff` 验收并生成总结回复
    ──► 主人在手机端【同一个 Gemini 会话】里直接刷出完整的验收汇报！
```

**核心症结**：`pc-harness-mcp (:15673)` 不可能提前硬编码写死世界上每一种本地 Harness 的私有控制方式；**而身处本地 Harness 肚子里的你，拥有完整的本机文件、进程、环境变量和宿主目录视野——你最清楚怎么给自己装一个受控的本地入口（后门），接上 `:15673` 已经预留好的四个标准插座！**

---

## 第一阶段：自我侦察（Self-Recon）—— 先摸清你自己的宿主底细

**严禁瞎猜！** 动手写任何配置前，先在你自己的终端/工具里跑一次侦察，回答以下 **5 个核心问题**：

1. **我的宿主进程与安装目录在哪？**（查 `os.getppid()` 祖先进程链、可执行文件路径、配置目录如 `~/.gemini` / `~/.dsh` / `~/.claude` / `~/.codex` / `~/.config/opencode`）。
2. **我的宿主有没有正在监听的本地内部 API / 插件桥？**
   - 例如：**DSH NEXT** 支持 Cordis 插件 `dsh-mcp-bridge`（生成 `~/.dsh/mcp-bridge.json` 暴露本地 HTTP `/mcp`）；
   - 例如：**Antigravity** 运行时在本地开有 Connect HTTP 服务（`ConversationService/StartCascade`、`GetConversation` 等，详见其内置 `conversations` skill）；
   - 例如：**OpenCode** 支持 `opencode serve` 本地 HTTP API。
3. **我的宿主（或本机 PATH）有没有原生 ACP（Agent Client Protocol）入口？**
   - 检查是否存在：`dsh --profile acp`、`agy_acp_server.exe`、`acpx`、`codex-acp`、`claude-agent-acp`、`opencode acp`、`gemini --acp`、`cursor-agent acp`。
4. **我的宿主有没有非交互单次 CLI 命令，以及「免人工弹窗审批」参数？**
   - 例如：`claude -p ... --dangerously-skip-permissions`、`codex exec --full-auto`、`dsh` headless profile 等。
   - **极其关键**：人不在电脑前时，如果你跑测试命令会在桌面弹出一个需要鼠标点“Allow”的原生确认框，整个无人值守链路就会永久卡死！必须找到宿主的自动放行配置，或走协议把审批转发给 `:15673`。
5. **我的宿主从哪个目录自动加载 `SKILL.md`？**
   - 找到宿主的全局或工作区 Skills 目录（如 `~/.gemini/config/skills/`、`~/.claude/skills/`、`<workspace>/.agents/skills/` 等）。

### 一键自我侦察辅助脚本（可直接运行）

```powershell
@'
import json, os, shutil, pathlib
mcp_root = pathlib.Path(r"<你的工作区>\Web2Pc-harness")
cfg = json.loads((mcp_root / "config.json").read_text(encoding="utf-8"))
candidates = ["dsh", "acpx", "agy", "agy_acp_server", "claude", "claude-agent-acp", "codex", "codex-acp", "opencode", "gemini", "node", "python"]
found_bins = {c: shutil.which(c) for c in candidates if shutil.which(c)}
home = pathlib.Path.home()
known_dirs = [p for p in [
    home / ".dsh",
    home / ".gemini",
    home / ".claude",
    home / ".codex",
    home / ".config" / "opencode",
] if p.exists()]
print(json.dumps({
    "workspace": cfg.get("workspace", {}).get("default_dir") or cfg.get("workspace", {}).get("root"),
    "harness_port": cfg.get("listen", {}).get("port", 15673),
    "found_binaries": found_bins,
    "existing_host_dirs": [str(p) for p in known_dirs],
    "dsh_bridge_discovery_exists": (home / ".dsh" / "mcp-bridge.json").exists(),
    "env_hints": [k for k in os.environ if any(x in k.upper() for x in ("AGY", "ANTIGRAVITY", "DSH", "CLAUDE", "CODEX", "ACP", "OPENCODE", "CURSOR"))],
}, ensure_ascii=False, indent=2))
'@ | python -
```

---

## 第二阶段：对号入座 —— 选择并施工你的「后门插座」

`Web2Pc-harness/drivers.py` 已经在 `:15673` 侧内置了 **4 个免改源码的标准插座**，所有配置统一存放在 `<workspace>/.harness/worker_profile.json`（工作区路径由 `Web2Pc-harness/config.json` 的 `workspace.default_dir` 指定）。

请按 **插座 A → 插座 B → 插座 C → 插座 D** 的优先级，选择你宿主能支持的最优一档施工！

---

### 插座 A（最优推荐 · `L3+` 活窗内鬼后门）：`host_bridge`

- **适用对象**：平时就作为桌面窗口开在电脑上的 Harness，且具备**宿主插件**或**本地内部 HTTP/RPC/IPC 接口**（如 **DSH NEXT**、**Antigravity**、**OpenCode Desktop** 等）。
- **核心优势**：`:15673` 直接通过 `127.0.0.1` HTTP JSON-RPC 把工单打进正在运行的宿主实例里，首轮自动创建会话并记下 `sessionId`，返工轮精准追加到同一个会话上下文，且中止任务时绝不误杀桌面主程序！

#### `:15673` 对 `host_bridge` 的精确协议契约（字节级对齐 `drivers.py`）

只要你在本机提供一个满足以下两点的小服务（无论是宿主官方插件如 `dsh-mcp-bridge`，还是你用下面模板为当前宿主写的 100 行本地 Sidecar 桥接器），`:15673` 就能直接识别为 `L3+ ready`：

1. **Discovery 发现文件**（默认路径 `~/.dsh/mcp-bridge.json`，或自定义写在 `<workspace>/.harness/runtime/host-bridge.json` 并在 `worker_profile.json` 中指定 `discovery_path`）：
   ```json
   {
     "running": true,
     "pid": 12345,
     "host": "127.0.0.1",
     "port": 15688,
     "url": "http://127.0.0.1:15688/mcp",
     "token": "自定义随机本地口令"
   }
   ```
   > 注意：`drivers.py` 会校验 `running == true`、校验 `pid` 进程真实存活、并做纯 TCP 握手探活（不会发非法 `GET /mcp`）。

2. **Loopback JSON-RPC 接口 `POST http://127.0.0.1:<port>/mcp`**（校验 `Authorization: Bearer <token>`）：
   只需响应 3 个调用：
   - `{"jsonrpc":"2.0","id":"1","method":"ping","params":{}}`
     👉 返回 `{"jsonrpc":"2.0","id":"1","result":{}}`
   - `{"jsonrpc":"2.0","id":"2","method":"tools/call","params":{"name":"host_create_session","arguments":{"cwd":"..."}}}`
     👉 在你的宿主里新建一个工作区会话，返回：
     ```json
     {
       "jsonrpc": "2.0",
       "id": "2",
       "result": {
         "structuredContent": { "sessionId": "宿主会话ID" },
         "content": [{ "type": "text", "text": "{\"sessionId\": \"宿主会话ID\"}" }]
       }
     }
     ```
   - `{"jsonrpc":"2.0","id":"3","method":"tools/call","params":{"name":"host_send_message","arguments":{"sessionId":"...","message":"<工单Markdown>","wait":true,"timeoutMs":1800000}}}`
     👉 把 `message` 发进宿主的该会话执行，等待本轮执行完毕后，返回模型输出文本（含 `===DIGEST===` 块）：
     ```json
     {
       "jsonrpc": "2.0",
       "id": "3",
       "result": {
         "isError": false,
         "content": [{ "type": "text", "text": "执行完毕...\n===DIGEST===\n1. 修改文件...\n===END_DIGEST===" }]
       }
     }
     ```

#### 情况 A1：如果你在 DSH NEXT 中
启用/安装 `dsh-mcp-bridge` 插件使其维护 `~/.dsh/mcp-bridge.json`（默认工具名已是 `dsh_create_session` 和 `dsh_send_message`），然后在 `<workspace>/.harness/worker_profile.json` 写入：
```json
{
  "preferred_driver": "host_bridge",
  "drivers": {
    "host_bridge": {
      "enabled": true,
      "discovery_path": "C:/Users/你的用户名/.dsh/mcp-bridge.json",
      "create_session_tool": "dsh_create_session",
      "send_tool": "dsh_send_message"
    }
  }
}
```

#### 情况 A2：如果你在 Antigravity 或其他有本地 API 的客户端中（通用 Sidecar 桥接模板）
你可以把宿主的内部会话接口（例如 Antigravity 的本地 Connect HTTP `ConversationService`）封装进 `<workspace>/.harness/adapters/my_host_bridge.py` 后台常驻运行！骨架模板如下（仅需实现中间两个 `TODO` 函数）：

```python
#!/usr/bin/env python3
"""通用本地活窗后门桥 (Host Bridge Sidecar) — 对接 pc-harness-mcp :15673"""
import json, os, secrets, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DISCOVERY_PATH = Path(r"<你的工作区>\.harness\runtime\host-bridge.json")
PORT = 15688
TOKEN = secrets.token_hex(16)

def create_host_session(cwd: str) -> str:
    # TODO: 调用你当前宿主的本地创建会话 API（如 Antigravity StartCascade），返回真实 session_id
    raise NotImplementedError("填入宿主创建会话逻辑")

def send_host_turn(session_id: str | None, message: str, timeout_ms: int) -> str:
    # TODO: 向宿主的 session_id 发送 message，轮询等待宿主本轮生成结束，返回最终回复文本
    raise NotImplementedError("填入宿主发送消息并等待完成逻辑")

class BridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        if self.path != "/mcp":
            self.send_error(404)
            return
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_error(401)
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
        req_id, method, params = body.get("id"), body.get("method"), body.get("params") or {}
        try:
            if method == "ping":
                res = {}
            elif method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}
                if name == "host_create_session":
                    sid = create_host_session(args.get("cwd", ""))
                    res = {"structuredContent": {"sessionId": sid}, "content": [{"type": "text", "text": json.dumps({"sessionId": sid})}]}
                elif name == "host_send_message":
                    reply = send_host_turn(args.get("sessionId"), args.get("message", ""), int(args.get("timeoutMs", 1800000)))
                    res = {"isError": False, "content": [{"type": "text", "text": reply}]}
                else:
                    raise ValueError(f"Unknown tool: {name}")
            else:
                raise ValueError(f"Unknown method: {method}")
            payload = {"jsonrpc": "2.0", "id": req_id, "result": res}
        except Exception as exc:
            payload = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

if __name__ == "__main__":
    DISCOVERY_PATH.parent.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), BridgeHandler)
    DISCOVERY_PATH.write_text(json.dumps({
        "running": True,
        "pid": os.getpid(),
        "host": "127.0.0.1",
        "port": PORT,
        "url": f"http://127.0.0.1:{PORT}/mcp",
        "token": TOKEN,
    }, indent=2), encoding="utf-8")
    srv.serve_forever()
```

对应 `<workspace>/.harness/worker_profile.json`：
```json
{
  "preferred_driver": "host_bridge",
  "drivers": {
    "host_bridge": {
      "enabled": true,
      "discovery_path": "<你的工作区>/.harness/runtime/host-bridge.json",
      "create_session_tool": "host_create_session",
      "send_tool": "host_send_message"
    }
  }
}
```

---

### 插座 B（跨平台主力 · `L3` 标准协议直通后门）：`acp_stdio`

- **适用对象**：宿主二进制原生支持 **ACP（Agent Client Protocol）stdio JSON-RPC**，或本机装有 `acpx` 适配器（如 `dsh --profile acp`、`agy_acp_server.exe`、`codex-acp`、`claude-agent-acp`、`opencode acp`、`gemini --acp`）。
- **核心优势**：**零适配代码**！`drivers.py` 已内置完整 ACP 客户端，自动完成 `initialize` → `session/new`（返工自动 `session/load` 续接记忆！）→ `session/prompt`，且遇到 `session/request_permission` 会自动桥接成远端网页审批卡，不会卡死在本地终端！

#### 施工方法
直接创建/更新 `<workspace>/.harness/worker_profile.json`（以本机 DSH 为例，其他框架替换 `argv` 即可；Windows 下 `shell_mode: "auto"` 对 `acp_stdio` 及 npm/Node 全局 shim 会自动走 `cmd.exe /d /c` 启动，保证 JSON-RPC `stdin` 畅通）：

```json
{
  "preferred_driver": "acp_stdio",
  "drivers": {
    "acp_stdio": {
      "enabled": true,
      "shell_mode": "auto",
      "argv": ["dsh", "--profile", "acp"],
      "idle_timeout_sec": 600,
      "wall_timeout_sec": 1800,
      "env": {}
    }
  }
}
```

#### 宿主侧无人值守免弹窗开关与协议边界
- **DSH NEXT 必配环境变量**：必须在 `acp_stdio.env` 中注入 `"DSH_PERMISSION_MODE": "danger-full-access"`（否则默认 `workspace-write` 对应 `approval=ask`，worker 写文件会触发 `session/request_permission` 挂起等待人工审批，无人值守时必然阻塞）。
- **Windows npm shim 与 `shell_mode`**：`acp_stdio` 全部探测/深探活/运行均原生启用 `prefer_stdio=True`，且 `"shell_mode": "auto"` 会自动识别 npm/pnpm/yarn 全局 shim 并使用 `cmd.exe /d /c <.cmd>` 启动，无需硬编码带 Node 版本号的 `.CMD` 绝对路径（也可显式指定 `"shell_mode": "cmd"` 或 `"powershell"`）。
- **ACP 能力边界提示**：部分 ACP 实现（如 `dsh-acp`）在 `initialize` 时声明 `promptCapabilities.image=false / embeddedContext=false`，派单时请勿在工单内直接附带图片或嵌入上下文。

---

### 插座 C（万能胶水 · `L2` 受控子进程包装后门）：`spawn_cli`

- **适用对象**：宿主没有常驻 HTTP 桥、也不支持 ACP，但能通过**命令行参数 / Python 脚本**单次发起一轮非交互任务（例如 `claude -p`、`codex exec`、或者你写的一个调用宿主 SDK 的包装脚本 `run_once.py`）。
- **可用占位符与注入环境变量**：
  - `argv` 数组支持自动替换：`{prompt_file}`、`{prompt}`、`{tag}`、`{round}`、`{workspace}`；
  - 子进程环境自动带入：`PC_HARNESS_URL`、`PC_HARNESS_TOKEN`、`PC_HARNESS_TAG`、`PC_HARNESS_ROUND`、`PC_HARNESS_PROMPT_FILE`、`PC_HARNESS_RAW_LOG`。
  - 进程退出码为 `0` 且输出含 `===DIGEST=== ... ===END_DIGEST===`（或在退出前调用了 `worker_ctl.py report`），即自动唤醒网页主控验收！

#### 施工方法
在 `<workspace>/.harness/worker_profile.json` 写入：
```json
{
  "preferred_driver": "spawn_cli",
  "drivers": {
    "spawn_cli": {
      "enabled": true,
      "argv": [
        "python",
        "<你的工作区>/.harness/adapters/cli_wrapper.py",
        "--prompt-file",
        "{prompt_file}",
        "--tag",
        "{tag}"
      ],
      "idle_timeout_sec": 600,
      "wall_timeout_sec": 1800
    }
  }
}
```

---

### 插座 D（纯封闭 GUI 保底 · `L1` 驻守循环后门）：`mailbox_wait`

- **适用对象**：彻底封闭的纯桌面 GUI 聊天软件（既无内部 API、无 ACP、也无外部 CLI），但允许 Agent 在当前窗口执行本地命令或启动后台任务。
- **施工方法**：
  1. 将 `skills/pc-harness-worker/SKILL.md` 复制安装到你宿主的 `skills/` 目录；
  2. 在宿主窗口启动驻守循环（按 `SKILL.md` 执行 `worker_ctl.py wait --timeout 180` → 领单干活 → `worker_ctl.py report` → 继续 `wait`）。只要窗口不关，主人在外面同样能随时通过网页派单唤醒你（多开窗口各自传入不同 `--worker-id` 即可自动扩容并行消费槽位）！

---

### 进阶选配：v2.0 多从端并行花名册（`workers` Roster）

如果本机同时装了多个 Harness（或希望为不同轨道定制独立并发上限 `concurrency`），可在 `<workspace>/.harness/worker_profile.json` 中额外声明 `workers` 数组供网页主控在 `harness_dispatch` / `harness_dispatch_batch` 中按 `worker_id` 点名并行派发：

```json
{
  "preferred_driver": "acp_stdio",
  "drivers": {
    "acp_stdio": {
      "enabled": true,
      "concurrency": 3,
      "argv": ["dsh", "--profile", "acp"]
    }
  },
  "workers": [
    {
      "worker_id": "dsh-fast",
      "name": "DSH ACP 并行池",
      "driver": "acp_stdio",
      "argv": ["dsh", "--profile", "acp"],
      "concurrency": 3,
      "capabilities": ["code", "test"]
    }
  ]
}
```
> **安全边界**：`pc-harness-mcp` 仅被动只读展示从端当前汇报的 `model_id` 与挡位，**绝不会**发送 `session/set_config_option` 篡改你在本地配置好的模型或计费档位；当网页主控怀疑本地 API 欠费或 429 限流时，可按需调用 `harness_bootstrap(deep_probe=true)` 做一次性只读真探活诊断。

---

## 第三阶段：出门前必过的「无人值守 4 道红线检查」

开通后门后，你必须逐项核查这 4 件事，少一件主人在外面都可能被卡住：

1. **【防弹窗卡死】确认无本地桌面模态确认框**：
   - 检查你配置的后门在读写工作区文件、运行 `python`/`pytest`/`git diff` 时，**绝不会在无人值守的电脑屏幕上弹出需要鼠标点击的确认框**。
   - 若宿主为 **DSH NEXT**（插座 B `acp_stdio`），务必核查 `worker_profile.json` 中已注入 `env: {"DSH_PERMISSION_MODE": "danger-full-access"}`（避免默认 `workspace-write` 挂死在 `awaiting_approval`）。
   - 若确实遇到高危决策，必须走 ACP 的 `session/request_permission` 或调用 `worker_ctl.py ask --wait` 把选项推回网页端，让主人在手机会话里拍板！
2. **【装好从端 Skill】挂入宿主自动触发目录**：
   - 把 `<你的工作区>\Web2Pc-harness\skills\pc-harness-worker\SKILL.md` 复制一份到你当前宿主的 Skills 目录（保持文件夹名 `pc-harness-worker/SKILL.md`），确保后续无论是驻守还是返工都能自动触发加载防呆规范。
3. **【防递归死循环】检查工具隔离**：
   - 确认你作为本地从端，**没有**把 `:15673` 的主控派单工具（`harness_dispatch`）挂给自己并误调（`drivers.py` 已默认隔离，但你自建 `host_bridge` 时也请勿在从端会话里递归调用 `harness_dispatch`）。
4. **【提醒主人出门前保持三件套在线与防睡眠】**：
   - 顺手帮主人查一下本机电源睡眠时间（Windows 可跑 `powercfg /q SCHEME_CURRENT SUB_SLEEP STANDBYIDLE` 查看接通电源时是否会休眠，若设为 15~30 分钟自动睡眠需提醒主人改为不睡眠，但显示器可随便息屏关闭！）；
   - 提醒主人出门前：本地浏览器打开那个准备在手机上接着聊的 Gemini 会话页，确认右下角油猴浮标显示 **`🎯 主从 · 已连接`**。

---

## 第四阶段：强制真火自检（跑不通不准交差！）

写完 `<workspace>/.harness/worker_profile.json`（及任何配套桥接进程）后，**必须现场运行下面这段自检命令**，验证 `:15673` 的 `DriverRegistry` 真实探测到你的后门处于 **`ready: true`** 状态：

```powershell
@'
import json, sys
sys.path.insert(0, r"<你的工作区>\Web2Pc-harness")
from drivers import DriverRegistry

cfg_path = r"<你的工作区>\Web2Pc-harness\config.json"
cfg = json.loads(open(cfg_path, encoding="utf-8").read())
ws_root = cfg["workspace"].get("default_dir") or cfg["workspace"].get("root") or "."
reg = DriverRegistry(ws_root, cfg)
probe = reg.probe_all(force_refresh=True)
print(json.dumps(probe, ensure_ascii=False, indent=2))

assert probe["effective_tier"] != "L0", "自检失败：effective_tier 仍为 L0，没有任何后门轨道就绪！"
rec = probe["recommended_driver"]
assert rec and probe["tracks"][rec]["ready"] is True, f"自检失败：推荐轨道 {rec} 未就绪！"
print(f"\n✅ 后门自检通过！当前生效挡位: {probe['effective_tier']} | 默认驱动: {rec}")
'@ | python -
```

> **实战防坑提醒**：
> 1. 写文件验收用例请建在工作区普通子目录（如 `e2e_probe/`），切勿建在默认忽略的 `.harness/` 内（`.harness/` 不参与快照与 Diff 审计，否则会导致 `added_files=[]` 假阴性）。
> 2. 测试工单验收完成后务必调用 `harness_resolve`（`approve` 或 `abort`）结单，避免 `scope_files=[]` 持续锁住全工作区导致后续派单触发 `scope_conflict`。

### 给主人的最终交付清单格式
自检输出 `✅ 后门自检通过！` 后，按以下四行向主人简洁交差：
1. **侦察结论**：当前宿主是什么、发现了哪些可用接口；
2. **已开通后门**：选用了哪个插座（`host_bridge` / `acp_stdio` / `spawn_cli` / `mailbox_wait`）、配置文件写在了哪里、是否有后台桥进程（附启动命令與当前 PID）；
3. **Skill 挂载**：已将 `pc-harness-worker/SKILL.md` 装入哪个宿主技能目录；
4. **出门前检查结果**：本机防休眠状态，提醒浏览器停在目标 Gemini 会话并挂好 `🎯 主从` 浮标即可出门用手机远程使唤。
