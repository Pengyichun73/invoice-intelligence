import { computed, reactive, ref } from 'vue'
import { INVOICE_FIELDS, errorFeedback } from '../api/client.js'

export const accuracyStatusLabels = Object.freeze({
  idle: '尚未预检', ready: '预检通过，等待确认', blocked: '预检阻断',
  running: '验收运行中', review_required: '需要人工审核', failed: '验收运行失败',
  acceptance_failed: '准确性验收未通过', ready_to_issue: '可签发验收记录',
  issued: '验收记录已签发', active: '索引已激活',
})

const pollingStatuses = new Set(['running', 'review_required'])

export function accuracyCheckResult(check) {
  if (check.code === 'ocr_optional') {
    return check.available === true ? '可用，作为辅助证据'
      : check.available === false ? '不可用，继续使用视觉证据' : '状态未确认，不作为前置条件'
  }
  return check.passed ? '通过' : '阻断'
}

export function accuracyCheckLabel(code) {
  return { index_complete: '索引完整性', index_inactive: '目标索引尚未激活',
    catalog_governed: '目录治理状态', schema_matches: '数据结构版本一致',
    ocr_ready: '历史 OCR 就绪检查（不调用识别；当前 OCR 为可选辅助）',
    ocr_optional: 'OCR 为可选辅助来源（离线不阻断视觉提取）',
    saved_ocr_reusable: '已保存 OCR 证据可复用（无需 OCR 在线）',
    case_index_ready: '案例索引已封存且投影完整',
    active_semantic_complete: '活动字段目录与语义索引完整',
    case_catalog_matches: '案例验证目录与活动目录一致（不一致需构建新案例版本）',
    sources_qualified: '登记成员当前准入及来源资格有效',
    original_matches: '原件与冻结 Gold 一致', targets_gold_supported: '目标字段有冻结Gold证据' }[code] || '验收检查'
}

export function accuracyFailureMessage(code) {
  const messages = { snapshot_changed: '目录、索引或 Gold 快照已变化，请重新预检。',
    enqueue_incomplete: '验收 Run 已登记但入队尚未完成，可确认恢复同一个 Run。',
    validation_run_failed: '正式验收 Run 已失败。符合恢复条件时可确认重试同一个 Run，刷新不会自动重试。',
    accuracy_gate_failed: '准确性门禁未通过，当前不能签发。',
    stage_evidence_missing: '缺少验收阶段证据，当前不能签发；请核对保存的运行证据。',
    target_or_baseline_regressed: '目标字段或 baseline 准确性退化，当前不能签发。',
    target_not_automatic: '目标字段未自动通过；人工审核可完成提取，但不能替代自动准确性证明。',
    memory_application_missing: '未取得目标字段实际应用案例模式的证据，不能签发记忆验收记录。',
    ocr_evidence_unavailable: '历史验收未保存可核验的 OCR 来源；当前 OCR 已改为可选辅助，请按当前视觉证据与自动准确性门禁重新检查。',
    validation_evidence_changed: '验收证据已变化，当前不能签发；请核对服务端证据。' }
  const prefix = 'wrong_automatic_field.'
  const field = typeof code === 'string' && code.startsWith(prefix) ? code.slice(prefix.length) : ''
  if (Object.hasOwn(INVOICE_FIELDS, field)) return `${INVOICE_FIELDS[field]}的自动提取值与冻结 Gold 不一致，当前不能签发。`
  return messages[code] || (code ? '验收未完成，请核对运行记录与门禁。' : '')
}

export function createCatalogAccuracyValidation({ api, onAcceptance = () => {},
  indexKey = 'semantic_index_version',
  schedule = setTimeout, cancel = clearTimeout }) {
  const state = reactive({ version: '', active: false, documentId: '', targets: [],
    reason: '', session: null, busy: false, error: '', notice: '', uncertain: false, confirmOpen: false, confirmMode: 'start' })
  let generation = 0
  const visible = ref(false)
  let timer = null
  let pendingRead = null

  const validReference = reference => typeof reference?.object_id === 'string' &&
    reference.object_id.trim().length > 0 && reference.object_id.length <= 128 &&
    typeof reference.checksum === 'string' && /^[a-f0-9]{64}$/.test(reference.checksum)
  const matches = session => session?.binding?.[indexKey] === state.version &&
    session.gold?.document_id === state.documentId && Array.isArray(session.targets) &&
    session.targets.length === state.targets.length && session.targets.every(path => state.targets.includes(path))
  const resumeOnly = computed(() => !!state.session?.run_id && state.session.failure_code === 'enqueue_incomplete')
  const checksPassed = () => Array.isArray(state.session?.checks) && state.session.checks.every(check => check.passed === true)
  const canPreview = computed(() => visible.value && !state.busy && !state.uncertain && !state.active &&
    !!state.documentId && !!state.targets.length && !resumeOnly.value && !pollingStatuses.has(state.session?.status) &&
    !(state.session?.status === 'failed' && state.session.run_id))
  const canStart = computed(() => canPreview.value && state.session?.status === 'ready' &&
    !state.session.run_id && !state.session.failure_code && matches(state.session) &&
    validReference(state.session.preview_reference) && checksPassed())
  const canResume = computed(() => visible.value && !state.busy && !state.uncertain && !state.active &&
    resumeOnly.value && state.session.status === 'ready' && matches(state.session) &&
    validReference(state.session.preview_reference) && checksPassed())
  const canIssue = computed(() => visible.value && !state.busy && !state.uncertain && !state.active &&
    state.session?.status === 'ready_to_issue' && !state.session.failure_code && !!state.session.run_id && matches(state.session))
  const canRetry = computed(() => visible.value && !state.busy && !state.uncertain && !state.active &&
    state.session?.status === 'failed' && state.session.retry_allowed === true &&
    !!state.session.run_id && /^[a-f0-9]{64}$/.test(state.session.retry_token || '') &&
    validReference(state.session.preview_reference) && matches(state.session))
  const canNewAttempt = computed(() => visible.value && !state.busy && !state.uncertain && !state.active &&
    state.session?.status === 'failed' && state.session.new_attempt_allowed === true &&
    !!state.session.run_id && matches(state.session))

  function clearTimer() {
    if (timer !== null) cancel(timer)
    timer = null
  }

  function pollLater() {
    clearTimer()
    if (visible.value && pollingStatuses.has(state.session?.status)) {
      timer = schedule(() => { timer = null; void refresh(false) }, 3000)
    }
  }

  function apply(session, restoreInputs = false) {
    if (session.status !== 'idle' && session.binding?.[indexKey] !== state.version) {
      throw new Error('验收状态与当前索引不一致，请重新读取')
    }
    state.session = session
    if (restoreInputs && session.gold?.document_id) {
      state.documentId = session.gold.document_id
      state.targets = [...(session.targets || [])]
    }
    if (['issued', 'active'].includes(session.status) && validReference(session.acceptance_reference)) {
      onAcceptance(session.acceptance_reference)
    } else onAcceptance(null)
  }

  function failure(cause) {
    return cause.status === 404 || cause.status === 405
      ? '正式目录验收接口尚未可用，请核对后端部署；当前输入已保留。'
      : errorFeedback(cause).message
  }

  async function refresh(latest = true) {
    if (!visible.value || !state.version || state.busy) return
    if (pendingRead) return pendingRead
    const current = generation
    const version = state.version
    const reference = latest ? null : state.session?.preview_reference
    state.busy = true
    clearTimer()
    const request = (async () => {
      try {
        const session = await api.catalogAccuracyValidation(version, reference)
        if (current !== generation || !visible.value) return
        apply(session, latest)
        state.uncertain = false
        state.error = ''
      } catch (cause) {
        if (current === generation && visible.value) {
          state.error = failure(cause)
          state.uncertain = true
        }
      } finally {
        if (current === generation && visible.value) {
          state.busy = false
          pendingRead = null
          pollLater()
        }
      }
    })()
    pendingRead = request
    return request
  }

  async function mutate(action, body, expectedRunId = null) {
    const current = generation
    const version = state.version
    let recoverStart = false
    let recoverPreview = false
    state.busy = true
    state.error = ''
    state.notice = ''
    clearTimer()
    try {
      const result = await api[action](version, body)
      if (current !== generation || !visible.value) return
      if (expectedRunId && result.run_id !== expectedRunId) throw new Error('恢复响应与已登记 Run 不一致，请读取服务端状态')
      if (action === 'issueCatalogAccuracy') {
        if (!validReference(result)) throw new Error('签发响应缺少有效验收引用，请读取服务端状态')
        state.session = { ...state.session, status: 'issued', acceptance_reference: result }
        onAcceptance(result)
      } else {
        apply(result)
        if (action === 'previewCatalogAccuracy' && result.run_id) {
          state.notice = `该快照已有验收 ${result.run_id}，当前状态：${accuracyStatusLabels[result.status] || '待核对'}。本次仅恢复已有记录，未启动新 Run。`
        } else if (action === 'startCatalogAccuracy' && result.status === 'failed') {
          state.notice = `提交已返回，但 ${result.run_id} 是既有失败验收；没有启动新的 Run，请核对失败原因。`
        } else if (action === 'previewCatalogAccuracy' && body.previous_run_id) {
          state.notice = result.recovery?.reuse_baseline
            ? '已准备复用识别证据的独立验收，尚未调用模型；确认费用后仅执行剩余匹配和校验。'
            : '独立验收预检已准备，尚未调用模型；需再次确认费用才能启动新 Run。'
        }
      }
      state.confirmOpen = false
    } catch (cause) {
      if (current === generation && visible.value) {
        state.error = failure(cause)
        // 写请求可能已落库；先恢复会话，禁止直接重复启动或签发。
        state.uncertain = action !== 'previewCatalogAccuracy'
        recoverStart = action === 'startCatalogAccuracy' && cause.code === 'request_timeout'
        recoverPreview = action === 'previewCatalogAccuracy' && !body.previous_run_id && cause.code === 'request_timeout'
        if (recoverPreview) state.uncertain = true
      }
    } finally {
      if (current === generation && visible.value) { state.busy = false; pollLater() }
    }
    if (recoverPreview && current === generation && visible.value) {
      state.busy = true
      try {
        const saved = await api.catalogAccuracyValidation(version, null)
        if (current !== generation || !visible.value) return
        if (matches(saved) && validReference(saved.preview_reference)) {
          apply(saved)
          state.uncertain = false
          state.error = ''
          state.notice = '预检等待超时，已读取匹配的服务端保存结果；未重复预检或启动 Run。'
        } else {
          state.error = '预检结果尚未确认，请稍后刷新状态；当前选择已保留，不要重复提交。'
        }
      } catch (cause) {
        if (current === generation && visible.value) state.error = failure(cause)
      } finally {
        if (current === generation && visible.value) { state.busy = false; pollLater() }
      }
    }
    if (recoverStart && current === generation && visible.value) {
      // 超时只读取同一快照的状态，不能自动重发收费请求。
      await refresh(false)
      if (current === generation && visible.value && !state.session?.run_id) {
        state.uncertain = true
        state.error ||= '启动结果尚未确认，请稍后读取状态，不要重复启动。'
      }
    }
  }

  function select(documentId, targets) {
    if (!visible.value || state.active || state.busy || resumeOnly.value || pollingStatuses.has(state.session?.status) || state.uncertain) return
    generation++
    clearTimer()
    state.documentId = documentId
    state.targets = [...new Set(targets)].filter(path => Object.hasOwn(INVOICE_FIELDS, path))
    state.session = null
    state.confirmOpen = false
    state.error = ''
    state.notice = ''
    onAcceptance(null)
  }

  function preview() {
    if (!canPreview.value) return
    state.session = null
    onAcceptance(null)
    return mutate('previewCatalogAccuracy', { gold_document_id: state.documentId, targets: [...state.targets] })
  }

  function requestStart() {
    if (canStart.value) { state.confirmMode = 'start'; state.confirmOpen = true }
  }

  function requestResume() {
    if (canResume.value) { state.confirmMode = 'resume'; state.confirmOpen = true }
  }

  function requestRetry() {
    if (canRetry.value) { state.confirmMode = 'retry'; state.confirmOpen = true }
  }

  function newAttemptPreview() {
    if (!canNewAttempt.value) return
    return mutate('previewCatalogAccuracy', {
      gold_document_id: state.session.gold.document_id, targets: [...state.session.targets],
      previous_run_id: state.session.run_id,
    })
  }

  function retry() {
    if (!state.confirmOpen || state.confirmMode !== 'retry' || !canRetry.value ||
      !state.reason.trim() || state.reason.trim().length > 2000) return
    return mutate('retryCatalogAccuracy', {
      preview_reference: { ...state.session.preview_reference }, run_id: state.session.run_id,
      retry_token: state.session.retry_token, reason: state.reason.trim(),
    }, state.session.run_id)
  }

  function start() {
    if (!state.confirmOpen || state.confirmMode !== 'start' || !canStart.value || !state.reason.trim() || state.reason.trim().length > 2000) return
    return mutate('startCatalogAccuracy', {
      preview_reference: { ...state.session.preview_reference }, reason: state.reason.trim(),
    })
  }

  function resume() {
    if (!state.confirmOpen || state.confirmMode !== 'resume' || !canResume.value || !state.reason.trim() || state.reason.trim().length > 2000) return
    return mutate('startCatalogAccuracy', {
      preview_reference: { ...state.session.preview_reference }, reason: state.reason.trim(),
    }, state.session.run_id)
  }

  function issue() {
    if (!canIssue.value) return
    return mutate('issueCatalogAccuracy', { run_id: state.session.run_id,
      gold_document_id: state.session.gold.document_id, targets: [...state.session.targets] })
  }

  function stop() {
    visible.value = false
    generation++
    clearTimer()
    pendingRead = null
    state.busy = false
    state.confirmOpen = false
  }

  function open(version, active = false) {
    stop()
    if (version !== state.version) {
      Object.assign(state, { version, documentId: '', targets: [], reason: '',
        session: null, error: '', notice: '', uncertain: false, confirmMode: 'start' })
      onAcceptance(null)
    }
    state.active = active
    visible.value = true
    return refresh()
  }

  return { state, canPreview, canStart, canResume, resumeOnly, canIssue, canRetry, canNewAttempt,
    newAttemptPreview, open, stop, refresh, select, preview,
    requestStart, requestResume, requestRetry, start, resume, retry, issue }
}
