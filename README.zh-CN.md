<p align="center">
  <img src="assets/logo.svg" width="88" height="88" alt="Antigravity Context Handoff logo" />
</p>

<h1 align="center">Antigravity Context Handoff</h1>

<p align="center">
  <strong>在长对话接近上下文上限或质量下降前，自动提醒并将工作平稳交接至全新会话。</strong>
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

在较长的编码对话中，随着上下文窗口逐渐填满，Agent 容易遗忘既有约束、重复读取文件、重复尝试已失败的方案，或在自动压缩后丢失关键细节。

**Antigravity Context Handoff** 是一个零第三方依赖的 Antigravity 原生插件。它会在后台持续监测当前会话的上下文占用与状态质量，在窗口接近上限或出现明显退化迹象时发出提醒，并将目标、已验证结果、待办事项与已排除方案整理后迁移至全新的干净会话。新会话完成工作区核对后接续工作，旧会话仅归档、不删除。

## 安装

环境要求：Antigravity（App、CLI 或 IDE）、Python 3.10+、Linux / macOS（或 WSL）。

**通过 Antigravity CLI 安装（推荐）**

```bash
agy plugin install https://github.com/buffmio/antigravity-context-handoff
```

**手动克隆安装**

```bash
git clone https://github.com/buffmio/antigravity-context-handoff.git ~/.gemini/config/plugins/context-handoff
```

- **更新**：重新执行上述 `agy plugin install` 命令，或运行 `git -C ~/.gemini/config/plugins/context-handoff pull`。
- **停用与卸载**：在 Antigravity 的 **Customizations** 页面中关闭或卸载；手动安装时直接删除 `~/.gemini/config/plugins/context-handoff` 即可。

## 使用说明

安装并启用后，**日常使用无需手动执行命令行**。

### 1. 自动后台监测

插件会在后台静默追踪上下文占用与对话质量，仅在达到以下条件时发出提醒：

| 级别 | 触发条件 | 行为 |
| :--- | :--- | :--- |
| **质量检查** | 上下文达到 `200,000` tokens、单会话步数过多，或出现反复重试、重复读文件等退化迹象 | 提示 Agent 评估当前会话健康状态，避免质量持续下滑。 |
| **建议交接（L1）** | 上下文占用达到 `70%`，或同时出现多项退化信号 | 建议在当前步骤完成后交接至新会话。 |
| **紧急交接（L2）** | 占用达到 `80%`、预计下一步输出将接近 `85%`，或已触发自动压缩 | 明确提示尽快交接；若已发生自动压缩，同时要求 Agent 重新核对磁盘文件状态，避免依据失真记忆继续修改代码。 |

### 2. 主动发起交接或查询用量

无需等待提醒，可随时通过自然语言、输入 `/context-handoff` 或点击内置快捷提示发起：

- *“评估当前上下文压力，判断是否需要交接”*（`"Assess current context pressure and decide whether to hand off"`）
- *“整理当前进度并交接至新会话”*（`"Prepare and dispatch a verified context handoff to a fresh conversation"`）
- *“统计当前会话的真实 token 用量”*（`"Report honest token usage for this conversation"`）

### 3. 交接流程

1. **等待安全节点**：等待正在进行的文件修改、构建或测试完成，不中途打断。
2. **生成结构化摘要**：整理任务目标、约束条件、**已验证结论（`VERIFIED`）**、**未验证事项（`UNVERIFIED`）**及已排除方案，自动拦截敏感密钥与未填占位符，不复制冗长的完整历史记录。
3. **创建并核对新会话**：自动创建沿用原模型、不置顶的 `Handoff: <目标>` 新会话。新会话先校验当前工作区目录、分支及代码改动与交接前一致，确认无误后再继续执行。
4. **安全归档旧会话**：仅在新会话确认接手后，才对旧会话执行可恢复归档，**绝不删除**。若任一环节核对失败，旧会话保持原样。

## 核心保障

- **只归档，不删除**：旧会话需通过 4 项安全检查并完成回读确认后才会归档，随时可恢复。
- **真实用量统计**：明确区分“当前窗口占用”与“会话累计消耗”，不估算未经对照验证的 token 节省比例。
- **轻量且保护隐私**：后台监测仅记录轻量统计指标，不保存对话正文与文件路径；监测异常时自动放行，不阻塞正常对话。
- **零第三方依赖**：全部代码基于 Python 3.10+ 标准库实现，开箱即用。

## 自定义配置（可选）

插件开箱即用，**常规场景无需配置**。

内置模型默认压缩前安全预算（按模型名前缀匹配；如需按模型理论上限调整，可在配置中覆盖）：
- **Gemini 4 Neon / Carbon / Hydrogen**：`512,000` tokens
- **其他 Gemini / GPT-5 / GPT-6**：`256,000` tokens
- **Claude**：`200,000` tokens
- **未识别模型**：不计算占用百分比，仅在发生压缩或出现退化信号时提醒

如需为自定义模型指定窗口上限或调整提醒阈值，可在插件数据目录下创建 `config.json`（默认路径 `~/.gemini/antigravity/plugin_data/context-handoff/config.json`，CLI / IDE 端随对应宿主数据目录 `antigravity-cli` / `antigravity-ide` 变化）：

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

| 配置项 | 含义 | 默认值与说明 |
| :--- | :--- | :--- |
| `context_windows` | 模型名称与上下文窗口大小（正整数 token 数）的映射 | 支持完整名称或前缀匹配（不区分大小写，最长前缀优先） |
| `quality_check_tokens` | 绝对体积质量检查阈值 | 默认 `200000`，设为 `0` 或 `null` 可关闭 |
| `quality_check_steps` | 单会话步数质量检查阈值 | 默认 `60` 步（需达到 `≥ 60K` tokens），设为 `0` 或 `null` 可关闭 |
| `l1_ratio` | L1 建议交接阈值 | 默认 `0.70`，需满足 `0 < l1_ratio < l2_ratio <= burst_l2_ratio <= 1.0` |
| `l2_ratio` | L2 紧急提醒阈值 | 默认 `0.80`，配置无效时自动回退默认值 |
| `burst_l2_ratio` | 突发增长前瞻预警阈值 | 默认 `0.85`，按 `当前占用 + max(近期最大单步增幅, 待发送估算)` 提前预警（当前占用与 Antigravity 界面一致，按 `input_tokens + cache_read_tokens + output_tokens` 统计） |

> 若环境中设置了 `AGY_CLI_AUTO_COMPACT_OVERRIDE`（支持正整数、`K`/`M` 或 `%`），插件将直接遵循该配置，不以内置默认值静默截断。

---

## 技术参考

<details>
<summary><strong>展开查看：监测信号、8 阶段协议与安全边界</strong></summary>

### 客观质量监测信号
后台钩子仅注册轻量的 `SessionStart` 与 `PreInvocation`（不注册 `Stop`，避免阻塞轮次结束），通过短哈希增量解析会话日志，在不保存明文内容的前提下识别以下信号：
- `long_trajectory`：单会话执行步数过长
- `tool_thrashing`：同一操作反复失败重试
- `redundant_reads`：重复读取已检查过的文件
- `output_noise_pressure`：大段工具输出造成上下文噪音压力
- `rewind_churn`：频繁回退或反复修改同一位置
- `soft_trim_loss`：早期工具输出已被截断丢失
- `stale_exploration_phase`：大量只读调研结束后转入代码修改阶段
- `l1_degradation_l2`：L1 占用（`≥ 70%`）叠加任意 `≥ 1` 项客观信号时直接升级为 L2 提醒

同时，极简守则 `rules/AGENTS.md` 在常规轮次保持静默，仅在明显出现注意力退化或结束高噪音调研阶段时引导 Agent 主动执行评估。

### 交接包校验与 8 阶段协议
1. **评估（Assess）**：综合监测状态、压缩次数与退化信号判断是否需要交接。
2. **安全点（Checkpoint）**：等待正在进行的编辑、构建或测试完成。
3. **生成与校验（Prepare & Validate）**：生成标准 **9 节**交接包（支持 `--track-repo` 记录嵌套子仓库指纹及 `porcelain_sha256` 未跟踪文件状态），校验必填字段、拦截 **15 类**常见密钥模式与占位符，严格区分 `VERIFIED` 与 `UNVERIFIED`。
4. **预检与派发（Preflight & Dispatch）**：校验工作区与 Git worktree 兼容性，创建 `Handoff: <目标>` 新会话并确认可见性。
5. **限时等待（Bounded Wait）**：旧会话暂停工作并静默等待最多 60 秒（不消耗模型 token）。
6. **原子握手（Atomic Handshake）**：新会话按用户语言回复，并执行单条原子 `confirm` 命令校验工作区、分支、diff 与权限一致性。
7. **安全归档（Close Source）**：全部通过 **4 项安全检查**后以可恢复方式归档旧会话并回读确认。
8. **诚实记账（Honest Usage）**：通过 `snapshot` / `usage` 统计单会话或跨交接链的真实 token 消耗；无对照基准时 `savings_percent` 恒为 `null`。

> **宿主接口说明**：自动创建新会话与自动归档旧会话依赖本地 Antigravity `ConversationService` 接口及 `brain/<id>/.system_generated/logs/` 目录布局。在接口不可用或受限的环境中，插件会自动降级为输出完整已校验的交接包供手动复制，并保持旧会话不被修改。

</details>

<details>
<summary><strong>展开查看：命令行离线诊断</strong></summary>

命令行由技能自动调用，也可在排查问题、离线审计或 CI 检查时手动运行（共 10 个子命令，执行 `--help` 查看完整列表）：

```bash
PLUGIN_DIR="${HOME}/.gemini/config/plugins/context-handoff"
CLI="${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py"

# 只读查看单个会话的真实上下文占用、压缩次数与累计用量
python3 "${CLI}" snapshot ~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl

# 汇总整条交接链上多个会话的真实累计 token 消耗
python3 "${CLI}" usage \
  ~/.gemini/antigravity/brain/<source-id>/.system_generated/logs/transcript.jsonl \
  ~/.gemini/antigravity/brain/<dest-id>/.system_generated/logs/transcript.jsonl

# 基于后台监测状态评估某个会话是否需要交接
python3 "${CLI}" assess --from-state --conversation-id <conversation-id>

# 查看某次交接任务的当前状态
python3 "${CLI}" status --handoff-id <handoff-id>
```

在仓库根目录运行 `agy plugin validate --strict .` 可校验本地插件包结构。

</details>

<details>
<summary><strong>展开查看：项目目录结构</strong></summary>

```text
antigravity-context-handoff/
├── plugin.json                         # Antigravity 插件清单
├── hooks.json                          # SessionStart 与 PreInvocation 钩子配置
├── README.md                           # 英文文档
├── README.zh-CN.md                     # 简体中文文档
├── LICENSE                             # MIT 许可证
├── assets/
│   └── logo.svg                        # 插件图标
├── hooks/
│   └── context_health.py               # 后台增量监测钩子（异常自动放行）
├── rules/
│   └── AGENTS.md                       # 轻量注意力自检守则
└── skills/context-handoff/
    ├── SKILL.md                        # 交接编排协议
    └── scripts/
        ├── handoff_core.py             # 公共常量、配置与原子 JSON 读写
        ├── handoff_packet.py           # 9 节交接包模板、校验与密钥扫描
        ├── handoff_workspace.py        # 工作区、Git 与子仓库状态核对
        ├── handoff_evidence.py         # 会话日志只读用量统计（snapshot / usage）
        ├── handoff_state.py            # 交接事务状态机与 4 项安全检查
        ├── conversation_bridge.py      # 会话服务桥接与静默等待
        └── handoff_cli.py              # 统一命令行入口（10 个子命令）
```

</details>

## 许可证

基于 [MIT License](LICENSE) 开源发布。
