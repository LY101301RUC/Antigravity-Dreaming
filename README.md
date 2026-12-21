# Antigravity Dreaming (`antigravity-dream`)

[![CI](https://github.com/LY101301RUC/Antigravity-Dreaming/actions/workflows/ci.yml/badge.svg)](https://github.com/LY101301RUC/Antigravity-Dreaming/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B%20stdlib%20only-green.svg)](https://www.python.org/)

> **Anthropic Dreaming 认知巩固模型 × Google Antigravity 原生架构与 Gemini 4** 的长期项目记忆整理插件。  
> A native memory consolidation plugin for Google Antigravity inspired by Anthropic's Dreaming architecture and engineered specifically for Antigravity hooks, scoped rules, Proposal Artifacts, and Gemini 4's long-context efficiency.

---

## 为什么做这个项目？（不是机械复刻 Claude Code）

长期在同一个项目工作区使用 AI Agent 时，只增不减的记忆和交接文档会产生严重的 **Memory Rot（记忆腐化）**：旧路径失效、新旧决策矛盾、相对时间（“昨天/上周”）错位、重复笔记挤占上下文。

本项目借鉴 Anthropic **Dreaming（四阶段巩固 + 非破坏性候选审阅）** 的核心思想，并针对 **Google Antigravity + Gemini 4** 做了四项原生重构：

1. **原生四分流落盘（对齐 Antigravity 规则加载机制）**：不把所有内容堆进单一扁平文件，而是自动分流写入工作区 `.agents/rules/dream-*.md`：
   - `dream-index.md`（`trigger: always_on`，严控 `≤ 120 行 / ≤ 6 KB`）：项目当前基线、关键入口与索引。
   - `dream-glob-<slug>.md`（`trigger: glob`）：按文件后缀/目录自动触发，平时 **0 token**。
   - `dream-topic-<slug>.md`（`trigger: model_decision`）：平时仅暴露一句话 `description`，命中主题时按需加载。
   - 重复出现的多步流程仅在审阅提案中建议升级为独立 `SKILL.md`，不污染规则预算。
2. **零 Token 后台记账与提醒**：通过原生 `hooks.json`（`Stop` + `SessionStart`）纯本地 Python 标准库运行，平时收集微摘要与到期提醒均**不调用大模型、消耗 0 额度**（`SessionStart` 通过 `systemMessage: ""` + `metadata.user_markdown` 仅向 UI 展示提醒）。
3. **面向 Gemini Helium 的单次全景综合**：本地脚本先做确定性预清洗与脱敏，并将输入包硬性约束在 **`≤ 44 KB` 且 `≤ 740 行`**（严格低于 Antigravity `read_file` 单次 `46,080 bytes / 800 lines` 上限），一次读取、避免多轮翻页空转烧额度。
4. **不可变暂存 + 6 项硬检 + 一键回滚**：所有候选变更先落入 `scratch/` 暂存区，通过 `dream_lint.py` 校验后生成可审阅的 **Proposal Artifact**；经用户确认后由 `commit_dream.py` 备份快照并原子提交，绝不触碰用户手写的 `GEMINI.md`、`AGENTS.md` 或项目源码。

---

## 架构概览

```text
┌──────────────────────────────────────────────────────────────────────┐
│ Layer 1: 零 Token 感知与门控层（hooks.json，Python 标准库，<25ms）     │
│  • Stop Hook: O(Δbytes) 字节偏移增量抽取微摘要 → .agents/dream/digests │
│  • SessionStart Hook: 满 20 次有效会话且满 7 天（或满 40 次）→ UI 提醒  │
│    （24 小时提醒冷却；自动过滤单轮寒暄、子智能体与 Dream 自身会话）      │
└──────────────────────────────────┬───────────────────────────────────┘
                                   ▼（用户按需触发，推荐 Gemini Helium）
┌──────────────────────────────────────────────────────────────────────┐
│ Layer 2: 确定性预清洗 + 全景四阶段巩固（prepare_dream.py + SKILL.md）  │
│  • 单包硬上限 ≤ 44KB & ≤ 740行（单次最多 30 会话，未含批次保留游标）    │
│  • 对照当前工作区真实文件树（Reality Grounding）消解矛盾、清理死路径    │
│  • 按四分流标准在 scratch/dream-staging/<run_id>/candidates/ 生成候选  │
└──────────────────────────────────┬───────────────────────────────────┘
                                   ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Layer 3: 6 项确定性 Linter + Proposal Artifact + 原子提交与快照回滚    │
│  • dream_lint.py: 命名空间/Frontmatter/预算/死链/相对日期/密钥 + 3次熔断│
│  • Proposal Artifact 供人工确认 → commit_dream.py 原子落盘并留存快照   │
└──────────────────────────────────────────────────────────────────────┘
```

---

## 快速安装

环境要求：**macOS / Linux**、**Python 3.9+**（零第三方依赖，仅使用标准库）与 **Google Antigravity**。

```bash
git clone https://github.com/LY101301RUC/Antigravity-Dreaming.git
cd Antigravity-Dreaming

# 1. 先做静态校验（不写入全局目录）
python3 scripts/deploy.py --dry-run

# 2. 部署到 Antigravity 全局插件目录 (~/.gemini/config/plugins/antigravity-dream)
python3 scripts/deploy.py
```

部署完成后，Antigravity Language Server 会自动发现并启用 `antigravity-dream` 插件（桌面端如未即时刷新插件列表，刷新界面或重启一次即可）。

---

## 日常使用

在 Antigravity 中打开任意项目工作区正常对话即可，后台会自动静默记账（运行态数据保存在项目的 `.agents/dream/` 下并自动生成 `.gitignore` 屏蔽，不污染项目 Git）。

需要整理或管理记忆时，推荐切换至 **Gemini Helium** 后直接输入以下口令：

| 口令示例 | 作用 |
| :--- | :--- |
| **`运行 dream`** | 打包未合入有效会话 → 全景整理与 6 项硬检 → 弹出 Proposal Artifact 审阅 → 确认后快照备份并原子写入 `.agents/rules/dream-*.md` |
| **`强制运行 dream`** | 即使当前没有新增未整理会话，也强制对照当前工作区最新文件树重审并清理现有 `dream-*.md` |
| **`查看 dream 状态`** | 只读查看当前工作区累计有效会话数、距上次整理时长、生效规则体积与可用回滚快照 |
| **`回滚 dream`** | 从 `.agents/dream/snapshots/` 一键恢复上一版（或指定快照）的 `dream-*.md` 与账本游标 |

---

## 工程化安全护栏与可调参数

### 内置防空转 / 防额度失控机制
- **单次读取硬上限**：`dream_bundle.json` 严格限制在 `≤ 44,000 bytes` 且 `≤ 740 行`，杜绝多轮 `read_file` 分页循环。
- **3 次校验熔断器**：`dream_lint.py` 连续失败 3 次即触发 `circuit_breaker_tripped`（退出码 `2`），强制中止重试。
- **O(Δbytes) 增量游标**：`Stop` 钩子记录 `last_byte_offset` 直接 `seek` 到文件末尾，且绝不跨越未刷盘完结的半行；单次最多读取 `2 MB`，单会话摘要滚动上限 `64 KB`。
- **防误计与防骚扰**：自动排除 Subagent/System 会话、单轮无操作寒暄与 Dream 自身会话；提醒后自动进入 `24 小时`冷却窗口。
- **文件隔离与垃圾回收**：禁止软链接逃逸与路径穿越；严禁修改用户手写 `GEMINI.md`/`AGENTS.md`；提交后自动清理超过 30 天的已合入陈旧摘要，且永不驱逐未合入会话。

### 环境变量可调阈值
| 环境变量 | 默认值 | 含义 |
| :--- | :--- | :--- |
| `DREAM_MIN_CONVERSATIONS` | `20` | 常规提醒所需的未合入有效会话数 |
| `DREAM_MIN_HOURS` | `168` | 常规提醒所需的间隔小时数（7 天） |
| `DREAM_FORCE_CONVERSATIONS` | `40` | 高频冲刺兜底提醒会话数 |
| `DREAM_REMIND_COOLDOWN_HOURS` | `24` | 同工作区两次提醒之间的冷却时长（小时） |
| `DREAM_TRACK_GLOBAL` | `0` | 设为 `1` 时将无工作区的闲聊也记录到独立全局目录 |

---

## 本地测试

仓库内置 24 项单元、并发、安全与极限压力测试（涵盖 120 会话积压压测、6MB 巨型日志半行断刷恢复、8 进程并发冲击、3 次熔断、软链接攻击拦截与 520 会话 GC）：

```bash
python3 -m unittest discover -s tests -v
```

---

## 目录结构

```text
Antigravity-Dreaming/
├── plugin/                          # 纯净的 Antigravity 运行期插件包
│   ├── plugin.json                  # 官方白名单插件清单
│   ├── hooks.json                   # Stop 增量微摘要 + SessionStart 零token提醒
│   ├── README.md                    # 插件包内嵌说明
│   ├── scripts/                     # 零依赖 Python 3.9+ 核心脚本
│   └── skills/dream/                # 四阶段巩固 Skill 及 rubric / proposal 模板
├── scripts/deploy.py                # 静态校验与原子部署脚本
├── tests/                           # 24 项单元、集成与对抗压测套件
├── .github/workflows/ci.yml         # 多版本 Python / 跨平台 CI
└── LICENSE                          # MIT License
```

## License

[MIT License](./LICENSE) © 2026 [LY101301RUC](https://github.com/LY101301RUC)
