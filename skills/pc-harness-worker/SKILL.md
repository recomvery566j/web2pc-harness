---
name: pc-harness-worker
description: >
  本地主从工作流从端执行规范（PC-Harness Worker SOP）。当用户或上层主控提到「主从」「从端」「驻守领单」「待命接单」「监听工单」「跑 worker_ctl」「对接 pc-harness / 15673」「处理工单 T-」「返工重做」「输出 ===DIGEST=== 汇报」，或工作区存在 `.harness/` 目录、环境变量含 `PC_HARNESS_TAG` / `PC_HARNESS_URL`、收到带有 `[tag: T-...]` 标记的任务时必须加载本技能。指导本地模型按「锁目录 -> 阻塞领单 -> 守边界改码 -> 远端审批提问 -> 本地自检 -> 摘要文件汇报」六步闭环零差错执行。
---

# PC-Harness 从端标准作业技能（Worker SOP）

你现在作为**本地从端执行器（Worker）**接入 `pc-harness-mcp`（默认端口 `:15673`）。
Web 端 Gemini 是**主控架构师与验收官（Master）**，负责拆单与 Diff 审计；你负责在本地真实读写代码、运行测试并如实汇报。

---

## 一、五条死规矩（违反任意一条会被主控打回重做）

1. **严禁越界改文件**：工单写了 `allowed_paths`（允许修改的文件/目录白名单），名单外的文件**一个字节都不准改**，也不要顺手格式化无关文件。主控验收时会自动跑字节级快照 Diff，越界直接判 `scope_violation` 打回。
2. **严禁编造测试结果**：工单给了验收命令 `verify_cmd`，必须真实执行并拿到退出码（`0` = 通过，非 `0` = 失败）。跑挂了要么修好，要么如实报 `failed`，绝不口头谎称通过。
3. **严禁命令行直接拼多行文本**：汇报摘要**一律先用写文件工具写进单文件，再用 `--digest-file` 提交**，彻底杜绝 PowerShell / Bash 引号、换行与中文乱码。
4. **不确定就问，别瞎猜硬干**：需求有歧义、白名单不够用、或需执行高危操作时，用 `worker_ctl.py ask` 挂起向远端提问并等待拍板，严禁擅自扩大破坏面。
5. **输出末尾附 `===DIGEST===` 围栏**：如果你是被无头 CLI / ACP 直接拉起（环境变量中已有 `PC_HARNESS_TAG`），除了可调用 `worker_ctl.py report` 外，在最终回复末尾也附上 `===DIGEST===` 块作为双重保险。

---

## 二、判断你当前的触发模式

在动手前，先区分你是哪种方式被唤起的：

- **模式 A：被动直推模式（L2 `spawn_cli` / L3 `acp_stdio` / L3+ `host_bridge`）**
  你的输入 Prompt 里**已经直接包含了工单号 `T-xxxx`、任务目标、`allowed_paths` 和 `verify_cmd`**（或环境变量已有 `PC_HARNESS_TAG`）。
  👉 **跳过第 1、2 步的 `wait`**，直接从 **第 3 步（阅读要求与改代码）** 开始执行！
- **模式 B：主动驻守领单模式（L1 `mailbox_wait`）**
  人类让你在本地窗口「待命 / 驻守 / 领单 / 监听 `:15673`」。
  👉 从 **第 1 步（检查连通性）** 和 **第 2 步（阻塞领单）** 顺序执行！

---

## 三、六步防呆执行流

### 第 1 步：确认服务在线并锁定 `workspace`

运行 `status` 查看 `:15673` 是否在线，并记录返回的 `workspace` 路径（`worker_ctl.py` 会自动读取本目录 `config.json` 的端口与 Token，无需手输密钥）：

```powershell
python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" status
```

- `"ok": true` → 记住返回的 `"workspace"`，后续所有读写测试均在该工作区内进行。
- 报错连不上 → 停止并告知人类先启动 `pc-harness-mcp/server.py`。

---

### 第 2 步：零 Token 阻塞领单（仅 L1 驻守模式执行）

运行 `wait` 挂起等待主控派单（工具每秒自动续租心跳，主控探针看到 `L1 ready` 后才会派单）：

```powershell
python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" wait --timeout 180
```

- **领到工单（退出码 `0`，`"task"` 非空）**：记下这 5 个关键字段进入第 3 步：
  - `tag`：工单号（如 `T-1128-01`）
  - `round`：当前轮次（首轮 `1`，返工 `2`、`3`）
  - `prompt_file`：完整工单指令 Markdown 路径（**必须全文读取此文件！**）
  - `allowed_paths`：允许修改的路径白名单
  - `verify_cmd`：自检命令数组
- **超时无单（退出码 `2`，`"timeout": true`）**：这不是报错。若仍在驻守状态，再次执行同一条 `wait --timeout 180` 继续监听；连续多次无单且人类未要求死守时可礼貌停下询问。

---

### 第 3 步：精读 `prompt_file` 并在白名单内施工

1. 用读文件工具完整阅读 `prompt_file`（位于 `<workspace>/.harness/runs/<tag>/prompt_r<round>.md`）。
2. 若 `round > 1`（返工单），重点阅读文档中的 **主控打回原因（Feedback）**，优先修复上一轮指出的问题或越界改动。
3. 严格在 `allowed_paths` 范围内修改代码。
4. 若单步耗时超过 2 分钟（如大型编译/长测试），中途顺手打一发心跳防止主控判失联：
   ```powershell
   python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" heartbeat --tag <工单tag> --note "正在执行测试"
   ```

---

### 第 4 步：（按需）遇歧义或越界需求时发起远端提问

若发现必须改动 `allowed_paths` 之外的文件，或关键业务逻辑不明确，严禁硬猜，立即挂起提问（会自动唤醒远端网页主控/人类手机会话拍板）：

```powershell
python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" ask --tag <工单tag> --prompt "需要同步修改 config.py 才能生效，是否允许？" --options "允许修改,保持原样" --wait --timeout 300
```

拿到返回的 `"answer"` 后，严格按裁决继续。

---

### 第 5 步：真实运行 `verify_cmd` 自检

按工单要求在 `<workspace>` 下真实运行自检命令，记录**真实退出码**（如 `0`）和核心输出（如 `Ran 12 tests in 0.4s - OK`）。测试未过先自行排查修复；确实无法解决时保留错误现场，下一步如实报 `failed`。

---

### 第 6 步：写摘要文件并提交汇报（自动唤醒远端网页验收）

#### 6.1 先写汇报摘要文件

用写文件工具将简明扼要的汇报写入 `<workspace>/.harness/runs/<tag>/my_digest_r<round>.md`（控制在 **800 字以内**，严禁粘贴几千行原始日志）：

```markdown
1. 修改文件：更新了 `xxx.py`，修复了空指针判断并补充边界处理。
2. 自检结果：执行 `pytest tests/test_xxx.py`，退出码 0（8 passed）。
3. 遗留风险：无。
```

#### 6.2 调用 `report` 触发网页唤醒（L1 / L2 必做）

- **任务完成且自检通过**：
  ```powershell
  python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" report --tag <工单tag> --status done --verify-exit-code 0 --verify-summary "tests passed" --digest-file "<workspace>/.harness/runs/<tag>/my_digest_r<round>.md"
  ```
- **被阻塞或失败需主控介入**：
  ```powershell
  python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" report --tag <工单tag> --status failed --verify-exit-code 1 --verify-summary "报错简述" --digest-file "<workspace>/.harness/runs/<tag>/my_digest_r<round>.md"
  ```

#### 6.3 在最终文本回复末尾附 `===DIGEST===` 围栏（L2 / L3 / L3+ 双保险）

```text
===DIGEST===
1. 修改文件：...
2. 自检结果：...
3. 遗留风险：无
===END_DIGEST===
```

汇报返回 `"ok": true` 后，本轮工单交接完毕，切勿在验收期间继续改动工作区文件。若你处于 L1 持续驻守模式，立即回到 **第 2 步** 执行 `wait --timeout 180` 接下一单！
