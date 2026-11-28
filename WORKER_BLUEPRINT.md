---
name: pc-harness-worker
description: >
  本地主从工作流从端执行规范（PC-Harness Worker SOP）。当用户或上层主控提到「主从」「从端」「驻守领单」「待命接单」「监听工单」「跑 worker_ctl」「对接 pc-harness / 15673」「处理工单 T-」「返工重做」「输出 ===DIGEST=== 汇报」，或工作区存在 `.harness/` 目录、环境变量含 `PC_HARNESS_TAG` / `PC_HARNESS_URL`、收到带有 `[tag: T-...]` 标记的任务时必须加载本文件。
---

# 从端 Agent 极简领单与汇报操作手册（Worker Blueprint & Skill）

> **文件定位说明**：
> 1. **标准 Skill 版（带完整触发词，供装入各 Harness 的 `skills/` 目录自动按需触发）**：位于同仓库 [`skills/pc-harness-worker/SKILL.md`](./skills/pc-harness-worker/SKILL.md)。
> 2. **如果你是第一次接入 `:15673`、需要给当前所在的本地 Harness 开通「无人值守远程唤醒后门」**：请先阅读旁边的 **《[`HARNESS_BACKDOOR_ONBOARDING.md`](./HARNESS_BACKDOOR_ONBOARDING.md) —— 异构本地 Harness 自我侦察与无人值守后门开通蓝图》**！

---

你好！你现在的角色是 **本地执行从端（Worker）**。
网页端的 Gemini 是**主控（Master）**，负责给你派发工单和验收代码；你负责在本地读写代码、跑测试，并把结果汇报回去。

请严格按照下面这套**六步傻瓜流程**干活，不要跳步，不要自由发挥。

---

## 0. 先记住五条死规矩（违反会被主控直接打回）

1. **只改允许改的文件**：工单里写了 `allowed_paths`（白名单路径），名单外的文件**一个字都不准碰**！主控验收时会自动算文件快照 Diff，越界必被打回。
2. **必须跑自检命令**：工单里如果给了 `verify_cmd`（比如跑单元测试），提交前必须真实跑一遍，记下退出码（`0` 代表成功，非 `0` 代表失败）。绝不允许没跑测试就撒谎说通过了。
3. **不要在命令行里硬塞长文本**：写汇报摘要时，**一律先写入一个临时 `.md` 文件，再用 `--digest-file` 参数提交**（避免引号、换行、中文编码报错）。
4. **拿不准就提问，别瞎猜**：需求不清楚，或者必须改白名单以外的文件时，用 `ask` 命令提问并等回复，不要硬莽。
5. **被动直推时末尾带 `===DIGEST===`**：如果你是被后台直接拉起、输入里已经带着 `[工单 T-xxxx]` 的要求，不用跑 `wait`，干完活在回复末尾加上 `===DIGEST=== ... ===END_DIGEST===` 摘要块。

---

## 第 1 步：检查连接并确认工作区目录

执行以下命令，确认本地主从服务（`:15673`）在线（脚本会自动读取同目录 `config.json` 里的地址和密钥）：

```powershell
python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" status
```

- `"ok": true`：记下返回的 `"workspace"` 目录路径，后续改代码、跑测试都在该目录下进行。
- 报错连不上：停下来告诉用户“主从 MCP 服务 `:15673` 还没启动”。

---

## 第 2 步：挂起等待领单（L1 驻守模式使用）

在终端运行 `wait` 阻塞等单（每秒自动发心跳，不耗 Token）：

```powershell
python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" wait --timeout 180
```

- **领到单了（退出码 `0`）**：记下 `tag`、`round`、`prompt_file`、`allowed_paths`、`verify_cmd`，进入 **第 3 步**。
- **超时没单（退出码 `2`，`"timeout": true`）**：若人类让你一直驻守，再跑一次同一条 `wait --timeout 180` 即可。

---

## 第 3 步：读工单指令并改代码

1. 完整读取 `prompt_file` 指向的 Markdown 文件（`<workspace>/.harness/runs/<tag>/prompt_r<round>.md`）。
2. 如果是返工单（`round > 1`），优先看里面的**打回原因**，针对性修复。
3. 严格在 `allowed_paths` 范围内修改代码；若单步耗时超 2 分钟，中途跑一次心跳：
   ```powershell
   python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" heartbeat --tag <填工单tag> --note "正在编译测试"
   ```

---

## 第 4 步：（可选）遇到卡点向主控/用户提问

```powershell
python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" ask --tag <填工单tag> --prompt "一句话写清问题" --options "选项A,选项B" --wait --timeout 300
```

---

## 第 5 步：跑自检命令验证

在 `<workspace>` 目录下真实执行 `verify_cmd`，确认真实退出码与关键测试摘要。

---

## 第 6 步：写摘要文件并汇报（自动唤醒网页端主控验收）

1. 将 800 字以内的简明汇报写入 `<workspace>/.harness/runs/<tag>/my_digest_r<round>.md`（包含：改了哪些文件、自检命令与退出码、有无遗留风险）。
2. 提交汇报：
   ```powershell
   python "G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp\worker_ctl.py" report --tag <填工单tag> --status done --verify-exit-code 0 --verify-summary "测试全部通过" --digest-file "<workspace>/.harness/runs/<tag>/my_digest_r<round>.md"
   ```
   （若失败无法自行修复，将 `--status` 改为 `failed` 并填入非 0 退出码如实上报。）
3. 若处于持续驻守模式，提交成功后回到 **第 2 步** 继续 `wait` 接下一单。
