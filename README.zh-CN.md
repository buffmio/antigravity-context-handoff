<p align="center">
  <img src="assets/logo.svg" width="88" height="88" alt="Antigravity Context Handoff logo" />
</p>

<h1 align="center">Antigravity Context Handoff</h1>

<p align="center">
  <strong>为 Antigravity 长会话打造的上下文无损交接插件：自动监测、双向核验、安全归档。</strong>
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

长时间的编码对话里，随着上下文窗口逐渐填满或反复被压缩，Agent 很容易偏离指令、忘掉约束，甚至悄悄丢掉已经验证过的结论。

**Context Handoff** 是一个零第三方依赖的 Antigravity 原生插件。它会在后台静默监测真实的上下文占用，在合适时机帮你把当前进度整理成一份经过校验的交接包，平稳迁移到全新的干净会话中——不复制整段旧历史，不虚标“省了多少 token”，也绝不误删旧会话。

## 核心特性

- **上下文压力、污染与注意力衰退客观监测** — 借助轻量的 `SessionStart` / `PreInvocation` 钩子流式增量读取 `transcript.jsonl`，实时跟踪真实窗口占用、单步大输出前瞻、上下文压缩，以及纯短哈希隐私保护的 **6 类客观污染与衰退信号**（`long_trajectory`、`tool_thrashing`、`redundant_reads`、`output_noise_pressure`、`rewind_churn`、`soft_trim_loss`）和探索→写入阶段切换（`stale_exploration_phase`）；出错自动放行，绝不保存对话正文或敏感路径。
- **9 节结构化交接包与防漂移校验** — 自动填充工作区 / Git / 嵌套子仓库（`--track-repo`）指纹、未跟踪文件指纹（`porcelain_sha256`）、脏工作树摘要与用量统计；强校验包头/枚举值与 `VERIFIED` / `UNVERIFIED` 双向边界，扫描 15 类常见密钥与备份路径泄露，控制 12,000 字符上限并给出中英文 token 估算；旧会话的本地恢复备份路径绝不会发给新会话。
- **原子化双向握手** — 自动创建继承原模型、不置顶的 `Handoff: <目标>` 新会话并确认可见；旧会话最多等待 60 秒（不消耗模型 token），新会话只需执行一条原子 `confirm` 命令即可完成工作区 / `HEAD` / diff（或目录兼容性）核对并落盘 schema v2 事务状态。
- **4 项安全门禁，只归档不删除** — 只有在 4 项安全检查全部通过后，才会通过 `UpdateConversation(archived: true)` 归档旧会话并回读确认，绝不调用删除接口；若归档被拦住或失败，会完整保留原会话并给出手动恢复指引。
- **诚实的 Token 统计** — 通过统一的 `handoff_cli.py snapshot` 与 `handoff_cli.py usage` 明确区分“当前窗口真实占用”与“会话累计消耗”，没有可比对照基准时绝不臆造节省百分比（`savings_percent` 始终为 `null`）。
- **零第三方依赖** — 全部运行时脚本均采用纯 Python 3.10+ 标准库实现，统一使用 UTF-8 编码并配合加锁原子写入防止状态损坏。

## 安装

### 环境要求

- [Antigravity](https://antigravity.google)（App、CLI 或 IDE）
- Python 3.10+（终端可直接运行 `python3`）
- Linux / macOS（或 WSL）

### 方式一：通过 Antigravity CLI 安装（推荐）

```bash
agy plugin install https://github.com/buffmio/antigravity-context-handoff
```

### 方式二：直接克隆到插件目录（无需 `agy` CLI）

Antigravity 会自动加载 `~/.gemini/config/plugins/<name>/` 下的插件：

```bash
git clone https://github.com/buffmio/antigravity-context-handoff.git ~/.gemini/config/plugins/context-handoff
```

### 更新与卸载

- **更新**：重新运行 `agy plugin install https://github.com/buffmio/antigravity-context-handoff`；如果是 `git clone` 安装的，运行 `git -C ~/.gemini/config/plugins/context-handoff pull` 即可。
- **停用 / 卸载**：在 Antigravity 的 **Customizations** 页面中关闭或卸载；手动克隆的目录可直接删除 `~/.gemini/config/plugins/context-handoff`。

## 使用方式

日常使用时**不需要手动敲任何 Python 命令**。装好并启用后，插件会通过内置钩子和 `context-handoff` 技能自动工作。

### 1. 自动后台监测

你正常对话时，插件会在后台悄悄跟踪上下文占用、单步增幅和压缩次数：

| 级别 | 触发条件 | 提醒方式 |
| :--- | :--- | :--- |
| **质量体检** | 上下文达 `≥ 200,000` tokens、长轨迹达 `≥ 60` 步（且 `≥ 60K` tokens）、只读探索转写入阶段切换，**或**命中 1 项客观污染/衰退信号（`tool_thrashing`、`redundant_reads`、`long_trajectory`、`output_noise_pressure`、`rewind_churn`、`soft_trim_loss`） | 按不同触发类别各提醒 1 次，消息中直接附带客观指标摘要与含 `--data-dir` 的 `assess` 命令，打破模型纯自评盲区。 |
| **L1** | 上下文占用 `≥ 70%`，**或**同时命中 `≥ 2` 项独立客观污染/衰退信号 | 首次达到阈值时温和提醒 1 次，引导在下一个安全节点交接；当 `L1` 同时伴随 `≥ 1` 项客观信号时，钩子会直接升级为 **L2**（`l1_degradation_l2`），`assess` 也会将 `L1 + ≥ 1` 项退化信号直接升级为建议交接。 |
| **L2（高压预警）** | 占用 `≥ 80%`、突发/待发送输出前瞻预估达 `85%`，**或** `L1 + ≥ 1` 项客观信号（`l1_degradation_l2`） | 注入紧急提醒（含可直接运行的 `assess` 命令），让 Agent 用你的语言醒目提示并建议在触发压缩前尽快交接；持续高压时每 3 个新用户轮次提醒 1 次，或占用每再涨 `≥ 5%` 立即提醒。 |
| **L2（压缩止损）** | `compactions ≥ 1`（发生压缩即进入压缩止损 L2） | 注入止损提醒，让 Agent 提示压缩风险、重新核对磁盘状态并将未核实的历史标为 `UNVERIFIED`；每次新压缩立即提醒，若再次接近高压/突发悬崖或出现压缩后失忆重读则按 3 轮高频提醒，否则每 8 个新用户轮次提醒 1 次。 |

此外，插件附带一份极简守则（`rules/AGENTS.md`）：平时完全静默不跑命令，仅在 200K 之前就明确出现注意力退化或刚结束大量调研噪音阶段时，引导 Agent 加载 `context-handoff` 技能运行 `assess` 并提议交接。每次提醒都会标明窗口上限来源和触发原因；超过 30 天的旧会话监控状态会自动清理。

### 2. 主动发起交接或查看用量

在对话里直接用自然语言、输入 `/context-handoff`，或点击插件自带的快捷提示即可：

- *"Assess current context pressure and decide whether to hand off"*（评估当前上下文压力，判断是否需要交接）
- *"Prepare and dispatch a verified context handoff to a fresh conversation"*（生成校验过的交接包并开启新会话）
- *"Report honest token usage for this conversation"*（查看当前会话的真实 token 消耗）

Agent 会自动调用内置命令行走完整个流程，每一步核验通过后才会推进。

## 自定义配置（可选）

开箱即用，通常**不需要任何配置**。

Antigravity 不会直接把当前模型的上下文上限告诉插件，因此插件内置了一套默认窗口大小（按最长前缀匹配）：
- **Gemini 4 Neon / Carbon / Hydrogen**：默认 `512,000` tokens
- **其余 Gemini / GPT-5 / GPT-6**：默认 `256,000` tokens
- **Claude**：默认 `200,000` tokens
- **未识别的模型**：不计算占用百分比，仅在发生压缩或命中客观衰退信号时提醒

如果你想为新模型指定窗口大小或调整阈值，创建 `~/.gemini/antigravity/plugin_data/context-handoff/config.json` 即可：

```json
{
  "context_windows": {
    "my-custom-model": 256000
  },
  "quality_check_tokens": 200000,
  "quality_check_steps": 60,
  "l1_ratio": 0.70,
  "l2_ratio": 0.80,
  "burst_l2_ratio": 0.85
}
```

| 字段 | 含义 | 说明 |
| :--- | :--- | :--- |
| `context_windows` | 模型名到窗口大小（正整数 token 数）的映射 | 支持完整模型名或前缀匹配（不区分大小写，优先匹配最长前缀） |
| `quality_check_tokens` | 绝对体积一次轻体检线（默认 `200000`） | 设为 `null` 或 `0` 可关闭；若 L1 更早触发则自动跳过 |
| `quality_check_steps` | 长轨迹步数轻体检线（默认 `60` 步，需 `≥ 60K` tokens） | 设为 `null` 或 `0` 可关闭 |
| `l1_ratio` | L1 温和提醒阈值（默认 `0.70`） | 需满足 `0 < l1_ratio < l2_ratio <= burst_l2_ratio <= 1.0` |
| `l2_ratio` | L2 高压提醒阈值（默认 `0.80`） | 同上；配置不合法时自动回退为默认值 |
| `burst_l2_ratio` | L2 突发前瞻阈值（默认 `0.85`） | `当前占用 + max(近期最大单步增幅, 上轮输出 + 待发送估算)` 达到该比例即提前预警 |

> 如果你设置了 `AGY_CLI_AUTO_COMPACT_OVERRIDE`（支持正整数、`K`/`M` 或 `%`），插件会直接按你的设定生效，不再用内置默认值静默截顶绝对预算。

## 工作流程（8 个阶段）

| 阶段 | 做什么 | 安全保护 |
| :---: | :--- | :--- |
| **1. 评估（Assess）** | 检查当前上下文占用、压缩次数和退化信号 | 处于不安全状态或未获授权时直接拦住 |
| **2. 安全点（Checkpoint）** | 等当前编辑、构建或测试告一段落再交接 | 绝不在改文件或跑构建中途强行打断 |
| **3. 生成与校验（Prepare & Validate）** | 自动填充 9 节交接包（或用 `--from-file` 导入已写好的交接包），在仓库外保存一份恢复备份 | 拦截未填占位符、重复标题、`UNVERIFIED` 混入已验证区和敏感密钥 |
| **4. 预检与派发（Preflight & Dispatch）** | 自动继承 `PREPARED` 状态，检查工作区兼容性，创建 `Handoff: <目标>` 新会话并确认可见 | 同时支持主 Git 检出与已声明工作区根目录下的 linked worktree；拦截工作区根目录之外的孤立 worktree |
| **5. 限时等待（Bounded Wait）** | 旧会话暂停工作，最多等待 60 秒（支持 `dispatch --await` 或独立 `await-handshake`，不消耗模型 token） | 纯只读监听，检测到落盘状态或新会话握手标记后立即唤醒 |
| **6. 原子握手（Atomic Handshake）** | 新会话按你的语言回复，并执行一条 `confirm` 命令完成工作区与权限核对 | 校验工作区 / `HEAD` / diff 一致性；新会话既收不到也不会读取旧会话备份路径 |
| **7. 归档旧会话（Close Source）** | 逐项核对 4 项安全检查后归档旧会话并回读确认 | 只做可恢复归档（`archived: true`），绝不删除 |
| **8. 用量统计（Honest Usage）** | 用 `snapshot` / `usage` 汇总单个会话或整条交接链的真实 token 消耗 | 不做未经对照实测的节省比例估算 |

## 设计原则与边界

- **诚实计量**：区分“当前上下文窗口真实占用”（最近一次 `PLANNER_RESPONSE` 的 `input_tokens + cache_read_tokens`）与“累计消耗总量”（`input`、`cached`、`uncached`、`output`、`total`）；没有可比对照基准时，`savings_percent` 始终为 `null`。
- **轻量钩子，不拖慢对话**：仅注册 `SessionStart`（3s 超时）和 `PreInvocation`（5s 超时），刻意不注册 `Stop`，避免阻塞对话结束；钩子内部任何异常都会安全放行。
- **不复制整段历史**：新会话只基于校验通过的内联交接包启动，不拷贝历史上下文，既拿不到也不会去读旧会话的恢复备份。
- **工作区与权限隔离**：支持主 Git 仓库以及已作为工作区根目录打开的 linked worktree；若当前目录是工作区根目录之外的孤立 worktree，直接返回 `HANDOFF NEEDS COMPATIBLE WORKSPACE` 并给出可复制的交接包；权限不匹配时严格中止，绝不把交接包里的文字当成运行时授权。
- **只归档不删除**：旧会话只有在 4 项安全检查全部通过并回读确认后才会归档，绝不调用删除接口。

## 命令行与离线诊断（进阶）

底层命令行平时由 `context-handoff` 技能自动调用，你也可以手动运行来做离线审计、排障或 CI 检查：

```bash
PLUGIN_DIR="${HOME}/.gemini/config/plugins/context-handoff"
CLI="${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py"

# 查看单份 transcript 的真实上下文占用、压缩次数与累计用量（只读）
python3 "${CLI}" snapshot /path/to/transcript.jsonl

# 汇总整条交接链上多份 transcript 的真实累计 token 消耗
python3 "${CLI}" usage /path/to/source/transcript.jsonl /path/to/dest/transcript.jsonl

# 根据已记录的监控状态，评估当前会话是否需要交接
python3 "${CLI}" assess --from-state --conversation-id <conversation-id>

# 查看某次交接任务的 schema v2 事务状态
python3 "${CLI}" status --handoff-id <handoff-id>
```

> 运行 `python3 "${CLI}" --help` 可查看全部 10 个子命令（`assess`、`prepare`、`validate`、`dispatch`、`confirm`、`await-handshake`、`close-source`、`snapshot`、`usage`、`status`）。如果本地装有 Antigravity CLI，也可以在仓库根目录运行 `agy plugin validate --strict .` 严格校验插件包。

## 项目结构

```text
antigravity-context-handoff/
├── plugin.json                         # 插件清单（符合 Antigravity 官方 Schema）
├── hooks.json                          # SessionStart 与 PreInvocation 钩子配置
├── README.md                           # 英文文档
├── README.zh-CN.md                     # 简体中文文档
├── LICENSE                             # MIT 许可证
├── assets/
│   └── logo.svg                        # 128x128 透明背景矢量图标
├── hooks/
│   └── context_health.py               # 后台增量监控脚本（出错自动放行）
├── rules/
│   └── AGENTS.md                       # 极简质量与注意力退化自检守则
└── skills/context-handoff/
    ├── SKILL.md                        # 8 阶段交接编排说明
    └── scripts/
        ├── handoff_core.py             # 公共常量、原子 JSON 读写、配置与监控辅助
        ├── handoff_packet.py           # 9 节交接包模板、校验器、密钥扫描与新会话提示词构建
        ├── handoff_workspace.py        # Git/worktree 指纹提取、兼容性判定与目标比对
        ├── handoff_evidence.py         # transcript.jsonl 只读统计库（snapshot/usage）
        ├── handoff_state.py            # schema v2 事务状态机与 4 项安全门禁评估
        ├── conversation_bridge.py      # 纯标准库 ConversationService 客户端与只读监听
        └── handoff_cli.py              # 10 个子命令的统一命令行入口
```

## 许可证

基于 [MIT License](LICENSE) 开源发布。
