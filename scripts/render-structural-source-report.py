"""根据受控诊断生成脱敏实施记录，不调用服务或改变治理事实。"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / ".data/run"
STATUS = {"eligible": "合格", "needs_source_revision": "可人工修订", "blocked": "阻断"}
REASONS = {
    "reviewed_source.alias_context_missing": "批准上下文待修订",
    "source.target_binding_missing": "未确定目标来源",
    "reviewed_source.reviewed_value_mismatch": "保存取值与审核值不一致",
    "reviewed_source.source_conflict": "已追溯不同取值冲突",
    "reviewed_source.source_conflict_unresolved": "旧冲突依据不足，待核实",
    "source.multiple_value_claims": "多个独立取值主张",
    "source.human_confirmation_required": "需确认真实标签和值框",
    "reviewed_source.value_reference_missing": "缺少匹配当前审核值的真实OCR引用",
    "reviewed_source.visual_conflict_or_unreadable": "保存视觉证据存在歧义或不可读",
}


def read(name):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def number(value):
    return "未保存" if value is None else f"{value:.6f}"


def render():
    before = read("structure-source-before-20261009.json")
    after = read("structure-source-after-20261009.json")
    operation = read("structural-source-revalidation-20261009.json")
    original = {row["example_id"]: row for row in before["items"]}
    revised = {row["example_id"]: row for row in operation["items"]}
    counters = read("structural-source-operation-counters-20261009.json")
    protected = ("review_fact_checksum", "admission_fact_checksum", "run_result_checksum",
                 "v1_state_checksum", "v2_manifest_checksum", "v2_ready_checksum")
    unchanged = {key: before[key] == after[key] for key in protected}
    if not all(unchanged.values()) or counters["model_sends"] or after["effective_mode"] != "shadow":
        raise RuntimeError("Historical integrity, send budget or mode verification failed")
    lines = [
        "# 结构关联与来源资格实施记录（2026-10-09）", "",
        "本轮不创建提取 Run，不构建 v3，不发布新目录、不恢复 apply。Schema、18字段、模型、Workflow、评分权重、阈值和分差不变。", "",
        "## 运行结果", "",
        f"26条批准案例：{after['source_counts']}。修复前：{before['source_counts']}。新增合格数为"
        f"{sum(row['status'] == 'eligible' and original[row['example_id']]['status'] != 'eligible' for row in after['items'])}。", "",
        "API、Extraction Worker、Memory Admission Worker 使用同一结构来源镜像，健康检查通过；前端已更新。复用依赖镜像及OCR缓存。", "",
        "运行镜像：`invoice-intelligence-source-evidence:20261009-structural-source`，"
        "`sha256:e2af7f4f7ddb429e96475302c61b8e3b308f40a1d54df96f5a86501e62f9964c`。", "",
        "新策略区分搜索候选、标签观察、完整取值主张；同来源同框重复观察可合并并保留原引用，同值异框不合并。"
        "历史冲突按保存的命名来源、值摘要与框追溯，依据不完整继续阻断但不称为真实冲突。", "",
        "表格关联复用 current_layout 的行、列头、区域及唯一值校验；新别名只采集可追溯结构锚点，不写入单图像素距离或业务值。"
        "旧批准条件不自动改写。共享框只检查其他字段实际选中的主张，不检查其未选搜索候选。", "",
        "## 用户入口", "",
        "1. 记忆准入 → 已批准 → 案例详情：查看全部观察、来源选择、真实框、具体阻断、独立资格记录。",
        "2. 显示可人工修订时，进入来源证据修订，明确选择真实标签和值框；失败保留输入。",
        "3. 上下文待治理时，进入字段语义 → 待治理别名 → pending，核对下面的独立修订。",
        "4. 批准修订只生成非活动目录；仍须合并目录、语义索引及发布校验，不能直接启用模式。",
        "5. 发布后在案例详情执行重新校验来源资格，不重复准入、不要求重新提取。", "",
        "## 待批准上下文修订", "",
    ]
    for proposal in operation["pending_context_revisions"]:
        lines.extend([
            f"- `{proposal['alias_text']}` → `{proposal['field_path']}`：候选 `{proposal['candidate_id']}`，"
            f"revision {proposal['revision']}，状态 `{proposal['status']}`。",
            f"- 原批准来源 `{proposal['source_alias_id']}`，目录 `{proposal['source_catalog_version']}`；"
            f"从{proposal['old_anchor_count']}项旧约束修订为{proposal['new_anchor_count']}项结构锚点，不继承批准。",
            f"- 直接证据：`{proposal['source_run_id']}` / `{proposal['source_evidence_id']}`。",
        ])
        references = [row.get("context_proposal_reference") for row in operation["items"]
                      if row.get("context_revision_candidate_id") == proposal["candidate_id"]
                      and row.get("context_proposal_reference")]
        for reference in references:
            lines.append(f"- 独立修订来源记录 `{reference['object_id']}` / `{reference['checksum']}`。")
    lines.extend(["", "修订合并仅接受已批准且ID绑定原来源的候选，保留全部原来源和决定清单。"
                  "多修订冲突、第三组不兼容条件或来源变化仍停止，不能按最新创建时间覆盖。", "",
                  "## 逐案例结果", "",
                  "完整26条案例ID、原值引用、观察类别、真实框、竞争及资格Artifact见本地 JSON。下表不记录发票业务值。", "",
                  "| Run / 字段 | 原状态 → 当前状态 | 分数 / 分差 | 最终字段门禁 | 直接阻断 |",
                  "|---|---|---|---|---|"])
    for row in after["items"]:
        check = row["direct_checks"]
        binding = check.get("binding") or {}
        gate = check.get("final_field_gate") or {}
        reasons = "；".join(REASONS.get(code, code) for code in row["reason_codes"]
                           if code != "source.pattern_unverified") or "无"
        lines.append(f"| `{row['run_id']}` / `{row['field_path']}` | "
                     f"{STATUS[original[row['example_id']]['status']]} → {STATUS[row['status']]} | "
                     f"{number(binding.get('top1_score'))} / {number(binding.get('score_margin'))} | "
                     f"{'通过' if gate.get('passed') else '未通过或缺失'} | {reasons} |")
    lines.extend(["", "## 来源选择与引用", "",
                  "未选定来源不等于当前值错误；仅搜索候选不提供绑定分数。对值不一致案例必须查看保存值与审核值的引用，不凭标签覆盖。", ""])
    for row in after["items"]:
        old = original[row["example_id"]]
        operation_row = revised[row["example_id"]]
        diagnostic = row.get("diagnostics") or {}
        lines.extend([
            f"- 案例 `{row['example_id']}`：`{old.get('evidence_id') or '未选定'}` → "
            f"`{row.get('evidence_id') or '未选定'}`；选择依据 `{diagnostic.get('selection_basis')}`；"
            f"下一步 `{','.join(diagnostic.get('next_actions') or []) or '无需人工关联'}`。",
            f"  资格记录 `{(operation_row.get('qualification_reference') or {}).get('object_id', '未写入')}`；"
            f"冲突追溯 `{(diagnostic.get('conflict_trace') or {}).get('status', '未记录')}`；"
            f"可修订观察 `{','.join(row.get('revision_evidence_ids') or []) or '无'}`。",
        ])
    lines.extend(["", "## 不变证明", "", "| 保护事实 | 修复后与基准一致 | SHA-256 |", "|---|---|---|"])
    for key in protected:
        lines.append(f"| `{key}` | 是 | `{after[key]}` |")
    lines.extend(["", "模型发送审计为空；本轮新增提取、Vision、OCR和远程模型发送为0。本地检索与重排正常执行。", "",
                  f"v1计数 `{after['v1_counts']}`；v2 definition和ready摘要均不变。有效模式 `{after['effective_mode']}`。", "",
                  "## 验证与依赖", "",
                  "最终173项后端Mock/SQLite定向回归通过；此前252项来源相关和118项准确性/提取安全回归通过。"
                  "70项前端测试、Vite构建及合成Playwright来源修订验证通过（正式治理写入0）。"
                  "保留Starlette测试客户端弃用提示，未跳过有效测试。", "",
                  "Router → MemoryGovernanceService → 来源重校验/修订/统一解析/Validator → 既有Port、Repository和Artifact存储；"
                  "别名pending修订通过FieldAliasLearningService和现有事务保存。无新公开API、表、业务字段或Workflow节点。", "",
                  "主要修改文件：field_alias_learning.py、source_evidence_resolution.py、reviewed_source_validation.py、"
                  "source_revalidation.py、source_evidence_revision.py、document_artifacts.py、memory_governance.py、"
                  "pattern_index_manifest.py；同步既有Port、Repository、API响应及MemoryAdmissions.vue诊断展示。", "",
                  "## 未完成事项与限制", "",
                  "采购方式上下文修订尚待用户批准，目录及语义索引尚未重新发布；真实缺框、未绑定、不同取值和未追溯冲突继续阻断。"
                  "不保证26条全部进入模式，不为成功投影补造框、不清除硬失败。新策略不能沿用旧资格或记忆放行记录授权apply。", "",
                  "原始诊断：`.data/run/structure-source-before-20261009.json`、`.data/run/structure-source-after-20261009.json`、"
                  "`.data/run/structural-source-revalidation-20261009.json`、`.data/run/structural-source-operation-counters-20261009.json`。", ""])
    (ROOT / "docs/structural-source-qualification-2026-10-09.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"case_count": len(after["items"]), "counts": after["source_counts"],
                      "historical_checks": unchanged, "effective_mode": after["effective_mode"]}))


if __name__ == "__main__":
    render()
