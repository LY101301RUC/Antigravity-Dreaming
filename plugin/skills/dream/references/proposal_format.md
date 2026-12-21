# Dream Proposal Artifact Template

Use this structure when creating `<ArtifactDir>/dream_proposal_<run_id>.md` (`UserFacing: true`, `RequestFeedback: true`). Keep explanations crisp and transparent so the user can audit every memory mutation in under 30 seconds.

```markdown
# Antigravity Dream — 记忆整理提案 (`<run_id>`)

> [!NOTE]
> 本次提案已通过 `dream_lint.py` 6 项确定性校验（Frontmatter 契约、行数与字节预算、本地路径真实性、绝对日期归一化、敏感信息扫描、保护文件隔离）。确认后将自动备份旧版快照并原子更新 `.agents/rules/dream-*.md`。

## 1. 整理概览
- **目标工作区**：`<workspace_root>`
- **纳入有效会话数**：`<unconsolidated_session_count>`
- **规则变更统计**：新增 `<added_count>` 个 / 更新 `<modified_count>` 个 / 淘汰移除 `<removed_count>` 个 / 保持不变 `<unchanged_count>` 个
- **总体积预算**：`<total_bytes>` / `24,000` bytes（`dream-index.md`：`<index_lines>` / `120` 行）

## 2. 关键变更摘要
- **新增沉淀**：
  - ...
- **冲突消解与纠偏**（以最新决定或当前磁盘文件为准覆盖旧记录）：
  - ...
- **淘汰与去噪**（已失效路径、过时方案或一次性排错噪音）：
  - ...

## 3. 分流文件明细
### `dream-index.md` (`always_on`)
- 变更说明或核心条目预览...

### `dream-glob-*.md` / `dream-topic-*.md`（如有）
- 文件名、触发条件（`globs` 或 `description`）与收录要点...

## 4. 可选：建议晋升为独立 Skill 的重复工作流（如无则填“无”）
- 若检测到跨多个会话重复执行的多步固定流程，简述建议名称与用途。
```
