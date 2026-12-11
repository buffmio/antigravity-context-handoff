<p align="center">
  <img src="assets/logo.svg" width="88" height="88" alt="Antigravity Context Handoff logo" />
</p>

<h1 align="center">Antigravity Context Handoff</h1>

<p align="center">
  <strong>监测长对话的上下文占用与状态变化，在窗口接近上限前将工作平稳交接至新会话。</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB.svg" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-2ea44f.svg" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/antigravity-native%20plugin-5b7cfa.svg" alt="Antigravity Native Plugin" />
</p>

<p align="center">
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

---

在较长的开发对话中，随着上下文不断累积，模型更容易遗漏早期约束、重复读取同一文件、反复尝试已经失败的方案，或在自动压缩后丢失关键细节。

**Antigravity Context Handoff** 是一个零第三方依赖的 Antigravity 原生插件。它会在后台持续追踪当前会话的上下文占用与运行状态：当窗口接近上限或对话质量出现下滑迹象时向 Agent 发出提醒，由 Agent 将任务目标、已验证结论、待办事项及已排除方案整理为精简摘要并带入新会话；新会话核对工作区一致后继续执行，原会话默认保留，仅在获得授权后执行可恢复归档，绝不删除。

## 安装

环境要求：Antigravity（App、CLI 或 IDE）、Python 3.10+、Linux / macOS（或 WSL；暂不支持原生 Windows）。

**通过 Antigravity CLI 安装（推荐）**

```bash
agy plugin install https://github.com/buffmio/antigravity-context-handoff
```

**手动克隆安装**

```bash
git clone https://github.com/buffmio/antigravity-context-handoff.git ~/.gemini/config/plugins/context-handoff
```

- **更新**：重新执行上述 `agy plugin install` 命令，或运行 `git -C ~/.gemini/config/plugins/context-handoff pull`。
- **停用与卸载**：在 Antigravity 的 **Customizations** 页面关闭或卸载；手动安装时直接移除 `~/.gemini/config/plugins/context-handoff` 即可。

## 核心功能

- **后台状态监测**：在后台静默统计当前窗口占用、执行步数与自动压缩情况（窗口占用 token 数按 `input_tokens + cache_read_tokens + output_tokens` 计算，与 Antigravity 客户端一致），同时识别反复重试、重复读文件、大段输出截断等异常趋势，仅在需要介入时触发提醒。
- **结构化会话交接**：不整段搬运冗长的历史记录，而是将当前进度整理为聚焦的交接摘要——明确区分**已验证结论（`VERIFIED`）**与**待验证事项（`UNVERIFIED`）**，保留约束条件与已排除方案，并自动拦截常见敏感密钥与未填占位符。
- **工作区核对与安全归档**：新会话启动后，先校验工作区目录、Git 分支、未提交改动及未跟踪文件是否与交接前一致（支持主仓库、工作区内的 Git worktree，以及包含嵌套子仓库的非 Git 目录）。原会话默认保留；如需关闭，也仅在核对通过且获得用户授权后设为可恢复归档，绝不执行删除。
- **Token 用量统计**：可通过对话让 Agent 查询，或直接运行命令行读取会话日志（插件不提供独立图形面板），获取单个会话的当前窗口占用、压缩次数与累计 token 消耗，也可合并统计多个指定会话的总 token 用量。

## 使用说明

安装并启用后，**日常使用无需手动输入命令**，后台监测会自动运行。

### 1. 自动提醒

常规对话期间插件保持静默；达到以下条件时，后台钩子会向 Agent 注入内部提醒，再由 Agent 在必要时告知用户：

| 级别 | 触发条件 | 对应行为 |
| :--- | :--- | :--- |
| **质量自查** | 上下文达到 `200,000` tokens、单会话达到 `60` 步（且占用 `≥ 60K` tokens），或出现反复重试、重复读文件等异常信号 | 提示 Agent 自查当前会话状态；若未发现异常则保持静默，用户无感知、继续原有任务。 |
| **建议交接（L1）** | 窗口占用达到 `70%`，或同时出现 `≥ 2` 项异常信号 | 正常完成本轮回复后，由 Agent 附带说明当前上下文占用，并建议在合适节点切换至新会话。 |
| **紧急交接（L2）** | 窗口占用达到 `80%`、`70%` 以上且伴随任意异常信号、当前占用加上单步突增估算达到 `85%`，或已触发自动压缩 | 明确提示尽快交接；若已发生自动压缩，同时要求 Agent 先核对磁盘上的真实文件状态，避免依据压缩后的残缺记忆修改代码。 |

### 2. 主动发起

无需等待提醒，可随时通过自然语言、输入 `/context-handoff` 或点击内置快捷提示触发：

- *“评估当前上下文压力，判断是否需要交接”*（`"Assess current context pressure and decide whether to hand off"`）
- *“整理当前进度并交接至新会话”*（`"Prepare and dispatch a verified context handoff to a fresh conversation"`）
- *“统计当前会话的 token 用量”*（`"Report honest token usage for this conversation"`）

### 3. 交接过程

1. **等待安全节点**：不中断正在进行的文件修改、构建或测试，待当前步骤结束后再开始整理。
2. **生成并校验摘要**：整理目标、约束、已验证结论（`VERIFIED`）、未验证事项（`UNVERIFIED`）与已排除方案，自动校验必填内容并拦截密钥或未填占位符。
3. **创建新会话并核对工作区**：默认沿用当前会话模型创建 `Handoff: <目标>` 新会话；新会话核对目录路径、Git 状态及继续任务所需的操作权限一致后再推进。
4. **确认后按需归档原会话**：原会话默认保留；若用户已授权关闭原会话，仅在新会话核对通过且确认在会话列表中可见后，才将原会话设为可恢复归档。若任一核对失败，原会话保持原样；若本地会话服务不可用，则直接输出已校验的完整交接摘要供手动复制。

## 隐私与可靠性

- **只归档，不删除**：原会话默认保留；如需关闭，须在新会话核对通过、确认新会话在会话列表中可见且获得用户授权后才会归档，随时可恢复。
- **不保存正文，不阻塞对话**：后台监测仅记录用量、计数与不可逆短哈希，不留存对话内容和文件路径；若监测脚本发生异常，会自动跳过，不影响正常对话。
- **独立隔离与自动清理**：各会话状态分开存储，自动跳过子代理（subagent）会话以免干扰主会话统计；超过 30 天未更新的状态文件会自动清理。
- **零第三方依赖**：全部代码基于 Python 3.10+ 标准库实现，开箱即用。

## 可选配置

默认配置已覆盖常见模型，**常规场景无需额外配置**。

内置模型的默认上下文窗口（按模型名前缀匹配，可在配置中覆盖）：
- **Gemini 系列**（Gemini 4 Neon / Carbon / Hydrogen 等）：`512,000` tokens
- **Claude 系列**（Claude Opus 5.5 / Sonnet 5.5 等）：`840,000` tokens
- **未识别模型**：不计算占用百分比，但仍保留压缩与异常信号提醒（可在 `config.json` 中自行指定窗口大小）

如需自定义模型窗口或调整提醒阈值，可在插件数据目录创建 `config.json`（默认路径 `~/.gemini/antigravity/plugin_data/context-handoff/config.json`，CLI / IDE 端分别对应 `antigravity-cli` / `antigravity-ide` 目录）：

```json
{
  "context_windows": {
    "my-custom-model": 256000
  },
  "quality_check_tokens": 200000,
  "quality_check_steps": 60,
  "l1_ratio": 0.70,
  "l2_ratio": 0.80,
  "burst_l2_ratio": 0.85,
  "handoff_retention_days": 30
}
```

| 配置项 | 说明 | 默认值与规则 |
| :--- | :--- | :--- |
| `context_windows` | 模型名称与上下文窗口大小（正整数 token 数）的映射 | 支持完整名称或前缀匹配（不区分大小写，最长前缀优先） |
| `quality_check_tokens` | 单次质量自查的绝对 token 阈值 | 默认 `200000`；设为 `0` 或 `null` 可关闭 |
| `quality_check_steps` | 单次质量自查的步数阈值 | 默认 `60` 步（需达到 `≥ 60K` tokens）；设为 `0` 或 `null` 可关闭 |
| `l1_ratio` | L1 建议交接比例 | 默认 `0.70`；三项比例须满足 `0 < l1_ratio < l2_ratio <= burst_l2_ratio <= 1.0`，无效时统一回退默认值 |
| `l2_ratio` | L2 紧急提醒比例 | 默认 `0.80`；同上校验规则 |
| `burst_l2_ratio` | 单步突增前瞻预警比例 | 默认 `0.85`；按 `当前占用 + max(近期最大单步增幅, 待发送估算)` 计算，达到该比例时提前预警 |
| `handoff_retention_days` | `SessionStart` 自动清理过期交接记录与交接包备份的保留天数 | 默认 `30` 天（进行中的 `DISPATCHED`/`VISIBLE`/`VERIFIED` 事务永不清理）；设为 `0` 或 `null` 可关闭 |

> 若环境中设置了 `AGY_CLI_AUTO_COMPACT_OVERRIDE`（支持正整数、`K`/`M` 或 `%`；其中 `%` 按当前模型窗口换算，绝对数值直接作为有效窗口），插件会直接按该配置生效，不会被内置默认值覆盖。

---

## 技术参考

<details>
<summary><strong>展开查看：监测信号、8 阶段交接协议与宿主边界</strong></summary>

### 自动识别的异常信号
后台钩子仅注册于 `SessionStart` 与 `PreInvocation`（不注册 `Stop`，避免拖慢轮次结束），以增量方式解析会话日志，仅提取计数与短哈希而不留存正文，用于识别以下信号：
- `long_trajectory`：单会话执行步数过长
- `tool_thrashing`：同一工具或命令反复失败重试
- `redundant_reads`：重复读取此前已检查过的文件
- `output_noise_pressure`：大段工具输出被多次截断，上下文噪音偏高
- `rewind_churn`：频繁回退并重新执行
- `soft_trim_loss`：早期工具输出已被系统裁剪丢失
- `stale_exploration_phase`：大量只读调研结束后转入代码修改阶段
- `l1_degradation_l2`：上下文已达 L1（`≥ 70%`）且叠加任意 `≥ 1` 项异常信号时，直接升级为 L2 提醒

同时，[rules/AGENTS.md](rules/AGENTS.md) 规则文件在日常对话中保持静默，仅在出现明显退化或结束高噪音调研阶段时引导 Agent 主动评估。

### 摘要校验与 8 阶段流程
1. **评估（Assess）**：结合后台状态、压缩次数与异常信号判断是否需要交接。
2. **安全点（Checkpoint）**：等待当前编辑、构建或测试完成。
3. **生成与校验（Prepare & Validate）**：生成固定的 **9 节**交接摘要（支持 `--track-repo` 记录嵌套子仓库指纹，并通过 `porcelain_sha256` 校验未跟踪文件状态），扫描 **15 类**常见密钥模式与占位符，严格区分 `VERIFIED` 与 `UNVERIFIED`。
4. **预检与派发（Preflight & Dispatch）**：校验工作区与 Git worktree 兼容性，创建 `Handoff: <目标>` 新会话并确认可见。
5. **限时等待（Bounded Wait）**：原会话暂停执行，静默等待最多 60 秒（不消耗模型 token）。
6. **原子握手（Atomic Handshake）**：新会话按用户语言回复，并执行单条 `confirm` 命令原子校验工作区、分支、改动及权限是否一致。
7. **归档原会话（Close Source）**：全部通过 **4 项检查**后将原会话设为归档，并回读确认。
8. **用量统计（Usage）**：通过 `snapshot` 统计单个会话日志，通过 `usage` 合并统计多个指定会话日志的 token 消耗。

> **宿主接口说明**：自动创建新会话与归档原会话依赖本地 Antigravity `ConversationService` 接口及 `brain/<id>/.system_generated/logs/` 日志目录布局。若接口不可用或受限，插件会自动降级为输出已校验的完整交接摘要供手动复制，并保持原会话不变。

</details>

<details>
<summary><strong>展开查看：命令行离线诊断</strong></summary>

日常交接由技能自动调用，排查问题或集成脚本时也可直接运行命令行（共 10 个子命令，执行 `--help` 查看完整列表）：

```bash
PLUGIN_DIR="${HOME}/.gemini/config/plugins/context-handoff"
CLI="${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py"

# 只读查看单个会话的当前窗口占用、压缩次数与累计消耗
python3 "${CLI}" snapshot ~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl

# 合并统计多个指定会话日志的累计 token 消耗
python3 "${CLI}" usage \
  ~/.gemini/antigravity/brain/<source-id>/.system_generated/logs/transcript.jsonl \
  ~/.gemini/antigravity/brain/<dest-id>/.system_generated/logs/transcript.jsonl

# 基于后台监测状态评估指定会话是否建议交接
python3 "${CLI}" assess --from-state --conversation-id <conversation-id>

# 查看指定交接任务当前的流转状态
python3 "${CLI}" status --handoff-id <handoff-id>
```

在仓库根目录执行 `agy plugin validate --strict .` 可校验本地插件清单与目录结构。

</details>

<details>
<summary><strong>展开查看：目录结构</strong></summary>

```text
antigravity-context-handoff/
├── plugin.json                         # 插件清单
├── hooks.json                          # SessionStart 与 PreInvocation 钩子配置
├── README.md                           # 英文文档
├── README.zh-CN.md                     # 简体中文文档
├── LICENSE                             # MIT 许可证
├── assets/
│   └── logo.svg                        # 插件图标
├── hooks/
│   └── context_health.py               # 后台增量监测脚本
├── rules/
│   └── AGENTS.md                       # 精简的会话质量自检规则
└── skills/context-handoff/
    ├── SKILL.md                        # 交接编排协议
    └── scripts/
        ├── handoff_core.py             # 公共常量、配置与原子 JSON 读写
        ├── handoff_packet.py           # 9 节交接摘要模板、校验与密钥扫描
        ├── handoff_workspace.py        # 工作区、Git 与子仓库状态校验
        ├── handoff_evidence.py         # 会话日志只读用量统计（snapshot / usage）
        ├── handoff_state.py            # 交接状态流转与 4 项归档检查
        ├── conversation_bridge.py      # 本地会话服务客户端与静默等待
        └── handoff_cli.py              # 统一命令行入口（10 个子命令）
```

</details>

## 许可证

基于 [MIT License](LICENSE) 开源发布。
