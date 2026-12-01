<script setup>
import { onActivated, onBeforeUnmount, onDeactivated, ref } from 'vue'
import { ChevronLeft, ChevronRight, RefreshCw, Search } from 'lucide-vue-next'
import PageHeader from '../components/PageHeader.vue'
import ResourceState from '../components/ResourceState.vue'
import { INVOICE_FIELDS, errorFeedback, formatCalendarDate, formatFieldValue } from '../api/client.js'
import { governanceApi } from '../api/governance.js'

const groups = ref([])
const selectedGroup = ref('')
const records = ref([])
const nextOffset = ref(null)
const offset = ref(0)
const runFilter = ref('')
const selected = ref(null)
const detail = ref(null)
const source = ref(null)
const page = ref(1)
const pageUrl = ref('')
const focusedField = ref('')
const loading = ref(false)
const groupsLoading = ref(false)
const detailLoading = ref(false)
const error = ref('')
const detailError = ref('')
let generation = 0
let listingGeneration = 0
let groupRequestGeneration = 0

const fieldRows = Object.entries(INVOICE_FIELDS)
const fieldStates = { present: '原件可读', absent: '原件不存在', unreadable: '无法辨认' }

function clearImage() {
  if (pageUrl.value) URL.revokeObjectURL(pageUrl.value)
  pageUrl.value = ''
}

function clearDetail() {
  generation++
  clearImage()
  selected.value = null
  detail.value = null
  source.value = null
  focusedField.value = ''
  detailError.value = ''
  detailLoading.value = false
  page.value = 1
}

async function loadGroups() {
  const current = ++listingGeneration
  const groupRequest = ++groupRequestGeneration
  groupsLoading.value = true
  error.value = ''
  try {
    const found = await governanceApi.frozenGoldGroups()
    if (current !== listingGeneration) return
    groups.value = found
    if (!found.some((item) => item.template_group === selectedGroup.value)) {
      selectedGroup.value = found[0]?.template_group || ''
      clearDetail()
    }
    await loadRecords(0, current)
  } catch (cause) {
    if (current === listingGeneration) error.value = cause.status === 404
      ? '冻结数据接口尚未部署，请重建 API 容器。'
      : errorFeedback(cause).message
  } finally {
    if (groupRequest === groupRequestGeneration) groupsLoading.value = false
  }
}

async function loadRecords(next = 0, current = ++listingGeneration) {
  if (!selectedGroup.value) { records.value = []; nextOffset.value = null; return }
  loading.value = true
  error.value = ''
  try {
    const found = await governanceApi.goldSources({
      gold_status: 'frozen', template_group: selectedGroup.value,
      ...(runFilter.value.trim() ? { run_id: runFilter.value.trim() } : {}),
      offset: next, limit: 30,
    })
    if (current !== listingGeneration) return
    records.value = found.items
    nextOffset.value = found.next_offset
    offset.value = next
    if (selected.value && !found.items.some((item) => item.document_id === selected.value.document_id)) clearDetail()
  } catch (cause) {
    if (current === listingGeneration) error.value = errorFeedback(cause).message
  } finally {
    if (current === listingGeneration) loading.value = false
  }
}

function chooseGroup(name) {
  if (name === selectedGroup.value) return
  selectedGroup.value = name
  clearDetail()
  void loadRecords(0, ++listingGeneration)
}

async function loadPage(current = generation) {
  if (!selected.value) return
  const requestedPage = page.value
  clearImage()
  try {
    const image = await governanceApi.goldPage(selected.value.document_id, requestedPage)
    if (current !== generation || requestedPage !== page.value) return
    pageUrl.value = URL.createObjectURL(image)
  } catch (cause) {
    if (current === generation && requestedPage === page.value) detailError.value = errorFeedback(cause).message
  }
}

async function openRecord(item) {
  clearDetail()
  const current = generation
  selected.value = item
  detailLoading.value = true
  try {
    const [fact, original] = await Promise.all([
      governanceApi.frozenGoldDetail(item.document_id),
      governanceApi.goldSource(item.document_id),
    ])
    if (current !== generation) return
    detail.value = fact
    source.value = original
    await loadPage(current)
  } catch (cause) {
    if (current === generation) detailError.value = errorFeedback(cause).message
  } finally {
    if (current === generation) detailLoading.value = false
  }
}

function movePage(delta) {
  const next = page.value + delta
  if (next < 1 || next > (source.value?.page_count || 0)) return
  page.value = next
  void loadPage()
}

function focusField(path, field) {
  focusedField.value = path
  if (field?.state === 'present' && field.page_number && field.page_number !== page.value) {
    page.value = field.page_number
    void loadPage()
  }
}

function boxStyle() {
  const field = detail.value?.fields?.[focusedField.value]
  const box = field?.bounding_box
  if (field?.state !== 'present' || field.page_number !== page.value ||
      !Array.isArray(box) || box.length !== 4) return null
  return {
    left: `${box[0] * 100}%`, top: `${box[1] * 100}%`,
    width: `${(box[2] - box[0]) * 100}%`, height: `${(box[3] - box[1]) * 100}%`,
  }
}

function refresh() { void loadGroups() }
onActivated(refresh)
onDeactivated(() => { listingGeneration++; clearDetail() })
onBeforeUnmount(() => { listingGeneration++; clearDetail() })
</script>

<template>
  <div>
    <PageHeader eyebrow="评估与标注" title="冻结数据" description="按模板组浏览已冻结的 Gold，逐项对照字段、原件与冻结版本。">
      <button class="icon-btn" title="刷新冻结数据" aria-label="刷新冻结数据" @click="refresh"><RefreshCw :size="18" /></button>
    </PageHeader>
    <div v-if="error && groups.length" role="alert" class="alert error frozen-read-error"><span>{{ error }}</span><button class="secondary-btn" :disabled="groupsLoading || loading" @click="refresh">重新读取</button></div>
    <div class="frozen-layout">
      <section class="frozen-groups" aria-label="模板组">
        <h2>模板组</h2>
        <ResourceState :loading="groupsLoading" :error="!groups.length ? error : ''" :empty="!groups.length" :has-content="groups.length > 0" empty-text="暂无冻结数据" @retry="refresh">
        <button v-for="group in groups" :key="group.template_group" type="button" class="frozen-group"
          :class="{ active: selectedGroup === group.template_group }" :aria-pressed="selectedGroup === group.template_group" @click="chooseGroup(group.template_group)">
          <span>{{ group.template_group }}</span><strong>{{ group.count }}</strong>
        </button>
        </ResourceState>
      </section>

      <section class="frozen-records" aria-label="冻结记录">
        <header><h2>{{ selectedGroup || '冻结记录' }}</h2><span>{{ groups.find((group) => group.template_group === selectedGroup)?.count || 0 }} 份</span></header>
        <form class="frozen-search" @submit.prevent="loadRecords(0)">
          <input v-model="runFilter" aria-label="按 Run ID 查询" placeholder="Run ID" />
          <button class="icon-btn" type="submit" title="查询 Run" aria-label="查询 Run"><Search :size="17" /></button>
        </form>
        <ResourceState :loading="loading" :empty="!records.length" :has-content="records.length > 0" :empty-text="selectedGroup ? '该条件下暂无冻结记录' : '请选择模板组'">
        <button v-for="item in records" :key="item.run_id" type="button" class="frozen-record"
          :class="{ active: selected?.document_id === item.document_id }" :aria-pressed="selected?.document_id === item.document_id" @click="openRecord(item)">
          <code>{{ item.run_id }}</code>
          <span>{{ formatCalendarDate(item.created_at) }} · {{ item.annotation_count }} 份标注</span>
          <small>{{ item.document_id }}</small>
        </button>
        </ResourceState>
        <div class="frozen-pagination">
          <button v-if="offset" class="icon-btn" title="上一页" aria-label="上一页" @click="loadRecords(Math.max(0, offset - 30))"><ChevronLeft :size="17" /></button>
          <button v-if="nextOffset !== null" class="icon-btn" title="下一页" aria-label="下一页" @click="loadRecords(nextOffset)"><ChevronRight :size="17" /></button>
        </div>
      </section>

      <section class="frozen-detail" aria-label="冻结字段和原件">
        <ResourceState :loading="detailLoading" :error="detailError" :empty="!selected" :has-content="Boolean(detail) && !detailLoading" empty-text="请选择冻结记录" @retry="selected && openRecord(selected)">
          <template v-if="detail">
            <header><h2>{{ detail.template_group }}</h2><span>已冻结 {{ formatCalendarDate(detail.frozen_at) }}</span></header>
            <div class="frozen-meta">
              <span>Run <code>{{ selected.run_id }}</code></span>
              <span>文档 <code>{{ detail.document_id }}</code></span>
              <span>标注 {{ detail.annotation_count }} 份</span>
              <span>裁决人 {{ detail.adjudicator_id || '未记录' }}</span>
              <span v-for="(value, name) in detail.versions" :key="name">{{ name }} <code>{{ value || '未记录' }}</code></span>
            </div>
            <div class="frozen-content">
              <div class="frozen-preview">
                <div class="frozen-page-nav">
                  <strong>原件图片</strong>
                  <button class="icon-btn" title="上一页" :disabled="page <= 1" @click="movePage(-1)"><ChevronLeft :size="17" /></button>
                  <span>{{ page }} / {{ source?.page_count || 0 }}</span>
                  <button class="icon-btn" title="下一页" :disabled="page >= (source?.page_count || 0)" @click="movePage(1)"><ChevronRight :size="17" /></button>
                </div>
                <div v-if="pageUrl" class="frozen-image"><img :src="pageUrl" :alt="`原件第 ${page} 页`" /><i v-if="boxStyle()" :style="boxStyle()" /></div>
                <p v-else class="frozen-empty">原件图片暂不可读取</p>
              </div>
              <div class="frozen-fields">
                <h3>冻结字段</h3>
                <button v-for="[path, label] in fieldRows" :key="path" type="button" class="frozen-field"
                  :class="{ active: focusedField === path }" :aria-pressed="focusedField === path" @click="focusField(path, detail.fields[path])">
                  <span><strong>{{ label }}</strong><small>{{ fieldStates[detail.fields[path]?.state] || '未记录' }}<template v-if="detail.fields[path]?.page_number"> · 第 {{ detail.fields[path].page_number }} 页</template></small></span>
                  <span class="frozen-value">{{ detail.fields[path]?.state === 'present' ? formatFieldValue(path, detail.fields[path].value) : '—' }}</span>
                  <small v-if="detail.fields[path]?.state === 'present' && focusedField === path" class="frozen-observed">原件可见文字：{{ detail.fields[path].observed_text }}</small>
                </button>
              </div>
            </div>
          </template>
        </ResourceState>
      </section>
    </div>
  </div>
</template>

<style scoped>
.frozen-layout{display:grid;grid-template-columns:minmax(170px,210px) minmax(220px,270px) minmax(0,1fr);gap:0;border:1px solid var(--line);border-radius:8px;min-height:560px;overflow:hidden;background:var(--surface)}
.frozen-groups,.frozen-records,.frozen-detail{min-width:0;padding:16px}.frozen-groups,.frozen-records{border-right:1px solid var(--line)}
h2,h3{margin:0;font-size:15px;line-height:1.4}h3{padding-bottom:10px;border-bottom:1px solid var(--line)}
.frozen-groups>button,.frozen-record{width:100%;border:0;border-bottom:1px solid var(--line);background:none;color:inherit;text-align:left;padding:12px 8px;cursor:pointer}
.frozen-groups>button{display:flex;justify-content:space-between;gap:8px;overflow-wrap:anywhere}.frozen-groups strong{color:#8fd1c4}
.frozen-groups>button.active,.frozen-record.active,.frozen-field.active{background:#1a3032;box-shadow:inset 3px 0 #79c5b2}
.frozen-records header,.frozen-detail>header{display:flex;justify-content:space-between;gap:8px;align-items:center;flex-wrap:wrap}.frozen-records header span,.frozen-detail header span{font-size:12px;color:var(--muted)}
.frozen-search{display:flex;gap:6px;margin:14px 0}.frozen-search input{min-width:0;width:100%}.frozen-record{display:grid;gap:5px}.frozen-record code,.frozen-meta code{overflow-wrap:anywhere}.frozen-record span,.frozen-record small{font-size:12px;color:var(--muted)}.frozen-pagination{display:flex;justify-content:space-between;margin-top:12px}
.frozen-empty{color:var(--muted);font-size:14px}.frozen-meta{display:flex;gap:8px 18px;flex-wrap:wrap;padding:12px 0;margin:10px 0;border-block:1px solid var(--line);font-size:12px;color:var(--muted)}.frozen-content{display:grid;grid-template-columns:minmax(0,1fr) minmax(290px,0.85fr);gap:18px}
.frozen-preview,.frozen-fields{min-width:0}.frozen-page-nav{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px}.frozen-page-nav strong{margin-right:auto}.frozen-image{position:relative;display:inline-block;max-width:100%}.frozen-image img{display:block;max-width:100%;max-height:75vh}.frozen-image i{position:absolute;border:2px solid #e3a34e;background:#e3a34e30;pointer-events:none}
.frozen-field{width:100%;display:grid;grid-template-columns:minmax(100px,0.8fr) minmax(0,1fr);gap:5px 12px;padding:10px 6px;background:none;color:inherit;border:0;border-bottom:1px solid var(--line);text-align:left}.frozen-field span:first-child{display:grid;gap:2px}.frozen-field strong{font-size:13px}.frozen-field small{color:var(--muted);font-size:12px}.frozen-value{font-size:13px;overflow-wrap:anywhere}.frozen-observed{grid-column:1/-1;overflow-wrap:anywhere}
@media(max-width:1150px){.frozen-layout{grid-template-columns:minmax(150px,0.8fr) minmax(190px,1fr) minmax(0,2fr)}.frozen-content{grid-template-columns:1fr}}
@media(max-width:720px){.frozen-layout{grid-template-columns:1fr}.frozen-groups,.frozen-records{border-right:0;border-bottom:1px solid var(--line)}.frozen-groups{display:flex;flex-wrap:wrap;gap:8px}.frozen-groups h2{width:100%}.frozen-groups>button{width:auto;border:1px solid var(--line);border-radius:6px}.frozen-records{max-height:270px;overflow:auto}}
</style>

