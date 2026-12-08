<script setup>
import { computed } from 'vue'
import { catalogConflictLabel } from '../views/catalogMergeDiagnostics.js'
import { localizedText } from '../api/client.js'

const props = defineProps({
  preview: { type: Object, default: null },
  current: { type: Object, default: null },
  overview: { type: Object, default: null },
})
const snapshot = computed(() => props.current?.snapshot?.preview || props.preview)
const overview = computed(() => props.current?.overview || props.overview)
const stages = computed(() => props.current?.stages || {})
const previous = computed(() => snapshot.value?.previous || {})
const fieldsOnly = computed(() => (props.current?.release_scope || snapshot.value?.release_scope || 'paired') === 'field_only')
const governance = computed(() => (props.current?.validation_mode || snapshot.value?.validation_mode || 'accuracy') === 'governance')
const changes = computed(() => [
  { key: 'added', label: '新增规则', items: snapshot.value?.added },
  { key: 'retained', label: '保留规则', items: snapshot.value?.retained },
  { key: 'removed', label: '待移除规则', items: snapshot.value?.removed },
])
const caseCount = computed(() => stages.value.case_prepare?.source_report?.eligible_count)
const previousReference = computed(() => previous.value.release_reference)
</script>

<template>
  <section class="publication-summary" aria-label="发布范围与变更摘要">
    <h3>本次发布摘要</h3>
    <p class="context-note">批准准入、索引投影、发布切换分别生效。以下为接口读取或快照事实，不代表实时来源已全部核验。</p>
    <dl class="summary-grid">
      <div><dt>发布范围</dt><dd>{{ fieldsOnly ? 'field_only · 仅字段能力' : 'paired · 字段与案例组合' }}</dd></div>
      <div><dt>发布依据</dt><dd>{{ governance ? '治理检查；不代表准确性通过' : '独立准确性验收流程' }}</dd></div>
      <div><dt>读取的活动目录</dt><dd><code>{{ overview?.active_catalog_version || '未返回活动目录' }}</code></dd></div>
      <div><dt>读取的活动字段索引</dt><dd><code>{{ overview?.active_index_version || '未返回活动字段索引' }}</code></dd></div>
      <div><dt>读取的活动案例索引</dt><dd><code>{{ overview?.released_binding?.index_version || '未返回活动案例索引' }}</code></dd></div>
      <div><dt>目标目录</dt><dd><code>{{ stages.prepare?.catalog_version || '尚未准备' }}</code></dd></div>
      <div><dt>目标字段索引</dt><dd><code>{{ stages.prepare?.index_version || '尚未准备' }}</code></dd></div>
      <div><dt>目标案例索引</dt><dd><code>{{ fieldsOnly ? '本次不启用案例记忆' : stages.case_prepare?.index_version || '尚未准备' }}</code></dd></div>
      <div><dt>案例准备时的合格数量</dt><dd>{{ fieldsOnly ? '不适用' : caseCount ?? '未返回，不能按零计' }}</dd></div>
      <div><dt>兼容性与来源检查</dt><dd>{{ current?.new_request_required ? '运行版本已变化，需重新预览' : current?.governance_check ? '已保存治理检查；切换前重新核验' : '未在本摘要确认；以服务端阶段结果为准' }}</dd></div>
    </dl>
    <p v-if="snapshot?.conflicts?.length" class="alert warning" role="status">发布预览阻断：{{ snapshot.conflicts.map(catalogConflictLabel).join('；') }}</p>
    <p v-else class="context-note">{{ snapshot ? '预览未列出冲突；不等于全部记忆冲突为零，也不代表已经发布。' : '尚无预览，冲突与变更未确认。' }}</p>
    <p v-if="current?.reason_code" class="context-note">服务端阶段依据：{{ localizedText(current.reason_code) }}</p>
    <details v-for="change in changes" :key="change.key">
      <summary>{{ change.label }} · {{ change.items ? change.items.length : '未返回' }}</summary>
      <ul v-if="change.items?.length"><li v-for="item in change.items" :key="item.rule_id"><code>{{ item.field_path }}</code> · {{ item.alias_text }} · {{ item.is_negative ? '负向别名' : '正向别名' }}</li></ul>
      <p v-else class="context-note">{{ change.items ? '本次快照没有此类规则。' : '接口未提供此类明细。' }}</p>
    </details>
    <p class="context-note">接口未单列“修改”项；请核对新增、保留及待移除明细，不自动把新增与移除合并解释为修改。待移除不代表已停用，现有移除门禁保持。</p>
    <details><summary>切换前版本与回退依据</summary>
      <p>目录：<code>{{ previous.active_catalog_version || '未保存' }}</code> · 字段索引：<code>{{ previous.active_index_version || '未保存' }}</code></p>
      <p>案例索引：<code>{{ previous.released_binding?.index_version || '未保存' }}</code></p>
      <p>发布引用：<code>{{ previousReference?.object_id || '未保存' }}</code></p>
      <p class="context-note">这些是创建快照时的版本，不承诺当前仍可回退。须在现有索引治理中重新核验引用、保留期和来源；本摘要不触发回滚。</p>
    </details>
  </section>
</template>

<style scoped>
.publication-summary { min-width: 0; margin: 16px 0; padding: 16px; border: 1px solid var(--line); border-radius: 8px; background: var(--surface-soft); }
.publication-summary h3 { margin: 0 0 10px; font-size: 16px; }
.summary-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 230px), 1fr)); gap: 14px; }
.summary-grid > div { min-width: 0; }
.summary-grid dt { font-size: 12px; color: var(--text-muted, var(--muted)); }
.summary-grid dd { margin: 6px 0 0; font-size: 14px; line-height: 1.6; overflow-wrap: anywhere; }
.publication-summary code,.publication-summary li { overflow-wrap: anywhere; }
.publication-summary details { margin-top: 12px; font-size: 14px; line-height: 1.7; }
.publication-summary summary { cursor: pointer; }
.publication-summary summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
</style>
