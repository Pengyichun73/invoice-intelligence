<script setup>
defineProps({ value: { type: String, default: 'unknown' } })

const statusLabels = {
  pending: '待准入', approved: '已批准', quarantined: '已隔离', rejected: '已拒绝',
  suspended: '已暂停', invalidated: '已失效', processing: '处理中', completed: '已完成',
  failed: '失败', indexed: '已索引', open: '未解决', accepted: '已绑定',
  review_required: '需审核', unresolved: '未解析', ignored: '已忽略', confirmed_correct: '确认正确',
  corrected: '已纠正', confirmed_incorrect: '确认错误', disabled: '已禁用',
  confirmed_empty: '已确认为空', empty_unconfirmed: '空值待确认',
  received: '已接收', pending_review: '待人工审核', idle: '未开始', active: '执行中',
  waiting: '等待后端', done: '已完成', not_reported: '未报告',
  recommend_approval: '建议批准', recommend_quarantine: '建议隔离', recommend_rejection: '建议拒绝',
  passed: '通过', warning: '风险', failed: '失败', unknown: '未知',
  review_required: '待人工确认', conflicting: '真实冲突',
  source_missing: '来源证据缺失', binding_unresolved: '关联未确定',
  alias_confirmed: '已确认值但未形成候选', alias_submitted: '候选已提交',
  alias_approved: '候选已批准', catalog_active: '已进入活动目录',
  dismissed: '已忽略', resolved: '已解决',
  conflicting: '结果冲突', corroborated: '结果一致', ocr_only: '仅文字识别',
  vision_only: '仅视觉识别', unavailable: '不可用', error: '异常',
  retryable: '可重试', failed_retryable: '等待重试', memory_pending: '记忆待处理',
  running: '运行中', overall: '总体', ready_to_activate: '未激活·待校验',
  index_active: '已激活',
  unavailable: '不可用',
  no_data: '未读取',
  quarantined: '已隔离',
  failed_retryable: '等待重试',
  consistent: '结果一致',
  invalid: '无效',
  observed: '已观察到', not_observed: '未观察到',
  insufficient_evidence: '证据不足', demonstrated: '收益达标', not_demonstrated: '未证明收益',
  segmenting: '正在分段', needs_boundary_review: '待确认边界', awaiting_submission: '待提交提取',
  too_many_invoices: '超过五张', extracting: '正在提取', dispatched: '已建立任务',
  queued: '排队中', proposed: '边界已确认', needs_review: '待确认边界',
}
</script>

<template>
  <span class="status-badge" :class="`status-${value}`">{{ statusLabels[value] || value }}</span>
</template>
