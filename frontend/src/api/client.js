import { accessToken } from '../auth/session.js'
import { beginRequestTiming } from './requestTiming.js'

import { goldValidationMessage } from './goldValidation.js'

const STATUS_MESSAGES = {
  400: '请求参数不符合接口要求',
  403: '无权限执行此操作',
  404: '请求的记录不存在',
  409: '数据已发生变化，请刷新后重试',
  422: '请求字段校验失败',
  429: '请求过于频繁，请稍后重试',
  500: '服务内部错误，请使用 trace 信息排查',
  503: '服务暂时降级，请稍后重试',
}

export const DEFAULT_REQUEST_TIMEOUT_MS = 5000

const RECOVERY_MESSAGES = {
  0: '请确认后端已启动并检查网络连接，然后重试。',
  403: '请确认当前账号具备对应治理权限。',
  409: '页面中的数据已经过期，请读取最新状态后重新操作。',
  429: '系统正在限流，请稍候再提交，避免连续点击。',
  503: '依赖服务暂时不可用，当前数据不会丢失，请稍后重试。',
}

let activeRequests = 0
const retryableWriteKeys = new Map()
const WRITE_KEY_TTL_MS = 5 * 60 * 1000

function publishRequestActivity(delta) {
  activeRequests = Math.max(0, activeRequests + delta)
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent('invoice:request-activity', { detail: { active: activeRequests } }))
  }
}

export const INVOICE_FIELDS = Object.freeze({
  invoice_unique_code: '发票唯一编号', company_name: '公司名称', invoice_collection_type_desc: '采集方式',
  invoice_number: '发票号', po_number: 'PO号', bookkeeping_datetime: '入账日期', buyer_name: '购方名称',
  attribute_1: '供应商编号', seller_name: '销货方名称', invoice_total_amount: '金额',
  invoice_total_tax_amount: '税额', invoice_total_tax_price: '价税合计', invoice_date: '开票日期',
  currency: '币种', is_seal: 'DN/CN', invoice_remark: '发票备注',
  batch_code: '批次号', voucher_number: '凭证号',
})

const VALIDATION_TYPE_MESSAGES = Object.freeze({
  datetime_from_date_parsing: (label) => `请输入有效的${label}`,
  datetime_parsing: (label) => `请输入有效的${label}`,
  date_from_datetime_parsing: (label) => `请输入有效的${label}`,
  date_from_datetime_inexact: (label) => `请输入有效的${label}`,
  value_error: (label) => `${label}不符合字段格式`,
  date_parsing: (label) => `请输入有效的${label}`,
  decimal_parsing: (label) => `${label}必须是有效数字`,
  string_type: (label) => `${label}必须是文本`,
  missing: (label) => `缺少${label}字段`,
  extra_forbidden: (label) => `${label}不是允许提交的字段`,
})

export function requestValidationFields(payload) {
  if (payload?.code !== 'request_validation_error' || typeof payload.message !== 'string') return {}
  const fields = {}
  const pattern = /body\.corrected_invoice\.([a-z_][a-z0-9_]*):([a-z_][a-z0-9_]*)(?=;|$)/g
  for (const match of payload.message.matchAll(pattern)) {
    const [, fieldPath, errorType] = match
    const label = INVOICE_FIELDS[fieldPath]
    const formatter = VALIDATION_TYPE_MESSAGES[errorType]
    if (label && formatter && !(fieldPath in fields)) fields[fieldPath] = formatter(label)
  }
  return fields
}

// 后端仍使用稳定英文枚举；这里只负责客户界面的中文呈现，不改变请求参数。
const DISPLAY_LABELS = {
  status: {
    pending: '待准入', approved: '已批准', quarantined: '已隔离', rejected: '已拒绝',
    suspended: '已暂停', invalidated: '已失效', processing: '处理中', completed: '已完成',
    failed: '失败', indexed: '已登记索引', open: '待处理', resolved: '已解决', dismissed: '已忽略',
    segmenting: '识别票据边界', needs_boundary_review: '待确认边界', awaiting_submission: '待提交提取', too_many_invoices: '超过五张',
    extracting: '正在登记提取', dispatched: '已登记提取', queued: '排队中', proposed: '边界已识别',
    needs_review: '待确认边界', received: '已接收', pending_review: '待人工审核',
  },
  operation: {
    approve_admission: '批准记忆准入', reject_admission: '拒绝记忆准入', quarantine_admission: '隔离记忆准入',
    requeue_admission: '重新排队评估', approve_field_alias: '批准字段别名', disable_field_alias: '禁用字段别名',
    resolve_conflict: '解决字段冲突', dismiss_conflict: '忽略字段冲突', disable_example: '禁用案例',
    invalidate_schema: '使 Schema 失效', rebuild_index: '登记索引重建', submit_feedback: '提交检索反馈',
  },
  label_type: { confirmed_correct: '确认正确', corrected: '人工纠正', confirmed_incorrect: '确认错误（负例）' },
  conflict_status: { open: '待处理', resolved: '已解决', dismissed: '已忽略' },
  conflict_type: { field_mapping: '字段映射冲突', semantic_binding: '字段语义冲突', evidence_conflict: '证据冲突', duplicate_alias: '别名重复' },
  alias_status: { pending: '待审批', approved: '已批准', rejected: '已拒绝', suspended: '已暂停', invalidated: '已失效' },
  evaluation_variant: { no_memory: '不使用记忆', pgvector_legacy: '历史向量方案', dense_only: '仅向量检索', sparse_only: '仅关键词检索', hybrid: '混合检索', hybrid_reranker: '混合检索 + 重排', hybrid_positive_negative_few_shot: '混合检索 + 正负案例', no_field_catalog: '无字段目录', static_field_descriptions: '静态字段描述', field_descriptions_aliases: '字段描述 + 别名', hybrid_context_anchors: '混合检索 + 上下文锚点' },
  evaluation_suite: { case_rag: '案例检索评估', trusted_memory_field_binding: '可信记忆与字段绑定评估' },
  bucket_dimension: { overall: '总体', document_type: '单据类型', field_path: '字段', vendor_template: '供应商模板', image_quality: '图片质量' },
  assessment_source: { deterministic: '确定性校验', model_advisory: '模型建议' },
  projection_status: { pending: '待处理', processing: '处理中', indexed: '已登记索引', failed: '投影失败', invalidated: '已失效' },
  evidence_source: { vision: '视觉识别', ocr: '文字识别', paddleocr: '本地文字识别', qwen: '云端视觉识别', combined: '多源结果' },
  readability: { readable: '可读', partially_readable: '部分可读', unreadable: '不可读', missing: '缺失' },
  provider: { paddlex_http: '本地 PaddleX', paddleocr: '本地 PaddleOCR', qwen: '千问云端', openai: 'OpenAI 云端', vision: '视觉模型' },
  document_type: { InvoiceExtraction: '发票', invoice: '发票', vat_invoice: '增值税发票', non_vat_invoice: '非增值税发票' },
  value_type: { string: '文本', str: '文本', decimal: '金额', date: '日期', datetime: '日期时间', boolean: '是/否', integer: '整数', number: '数值' },
  resource_type: { memory_admission: '记忆准入', field_alias: '字段别名', memory_conflict: '记忆冲突', reviewed_example: '审核案例', index_version: '索引版本', schema: 'Schema' },
}

export function displayLabel(value, group = 'status') {
  if (value === null || value === undefined || value === '') return '未记录'
  return DISPLAY_LABELS[group]?.[value] || value
}

const TEXT_ENUM_LABELS = {
  'Accuracy publication source not qualified': '正式记忆来源资格已失效；当前提取将使用无记忆路径，请重新开始提取。',
  'Accuracy publication active versions changed': '正式记忆索引组合已变化；当前提取不会使用旧记忆，请重新开始提取。',
  'Accuracy publication acceptance required': '正式组合的验收证据不可用或已过期，提取尚未启动；请由管理员恢复并核验发布证据，刷新或重复上传无法解决。',
  'Isolated Run binding changed': '运行保存的版本与当前有效版本不一致；请由管理员恢复版本及审核处理，无需重复审核字段',
  'Pattern sealed projection changed': '封存案例索引的投影已变化，记忆放行失效；请由管理员核验索引，不要重复提交审核',
  'Sealed example index is read-only; register a new index': '已封存案例索引不能追加或重投影；请建立新的非活动索引版本',
  'Correct action must change the model value: ': '人工修正必须改变原值；原值正确时请选择“明确确认正确”：',
  'Selected OCR reference conflicts with the reviewed field': '所选 OCR 框与审核字段冲突；空值无需选择值框，请取消选框后提交',
  'Selected OCR association does not match the reviewed value': '所选 OCR 关联未通过审核值或结构核验，请核对字段、值及来源，或取消可选框关联',
  'Selected OCR reference does not match the reviewed value': '所选 OCR 框内文字与审核值不一致，请核对或取消选框',
  'Selected OCR reference is outside the saved current scope': '所选 OCR 框不属于已保存的当前范围，请重新选择或取消选框',
  confirmed_correct: '明确确认正确',
  confirmed_incorrect: '明确确认错误',
  conflicting: '多源结果冲突',
  corroborated: '多源结果相互印证',
  consistent: '多源结果一致',
  ocr_only: '仅文字识别获得结果',
  vision_only: '仅视觉模型获得结果',
  insufficient_evidence: '证据不足',
  unresolved: '无法确定',
  unavailable: '服务不可用',
  'ocr_comparison.layout_evidence_missing': '没有形成可验证的布局关联证据',
  'ocr_comparison.field_assignment_ambiguous': '同一标签对应多个字段候选',
  'ocr_comparison.selected_association_unverified': '选中的标签和值框关系未验证',
  'ocr_comparison.value_position_unresolved': '值框位置无法唯一确定',
  'ocr_comparison.summary_row_not_unique': '汇总行不唯一',
  'semantic_context.repeated_header_boundary': '重复表头形成了新的表格边界',
}

export function localizedText(value) {
  if (value === null || value === undefined || value === '') return '未记录'
  return Object.entries(TEXT_ENUM_LABELS).reduce(
    (text, [source, label]) => text.replaceAll(source, label),
    String(value),
  )
}

export class ApiError extends Error {
  constructor(status, code, message, payload = null, fieldErrors = {}, traceId = null) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.payload = null
    const safeAliasReasons = {
      'Alias already exists in the current field catalog': 'already_exists',
      'Alias already has a governance candidate': 'already_exists',
      'Alias candidate has unresolved competing field mappings': 'unresolved_mapping',
      'Alias collides with a canonical field label and cannot be promoted': 'canonical_collision',
      'Alias is already a canonical field label': 'canonical_collision',
      'Alias candidate revision is stale': 'stale_revision',
      'Alias candidate is not eligible for approval': 'wrong_status',
      'Only pending alias candidates may be rejected': 'wrong_status',
      'Alias candidate belongs to a different Entity Schema version': 'schema_mismatch',
      'Alias conflicts with an approved Catalog mapping': 'catalog_conflict',
      'Current field semantic catalog is empty': 'catalog_unavailable',
      'Current field semantic catalog has mixed versions': 'catalog_unavailable',
      'Draft Catalog alias was not persisted': 'catalog_persistence',
      'Draft Catalog contains a non-approved alias': 'catalog_persistence',
      'Field alias approval conflicts with current state': 'catalog_persistence',
    }
    this.aliasConflict = status === 409 ? safeAliasReasons[payload?.message] || null : null
    const safeAdmissionReasons = {
      'A current deterministic quality assessment is required before approval': 'assessment_missing',
      'Deterministic quality failures cannot be overridden by human approval': 'quality_failed',
      'Open memory conflicts must be resolved before approval': 'conflict_open',
      'Only reviewed and valid examples may be approved': 'invalid_review_fact',
      'Memory admission revision is stale': 'stale_revision',
      'Memory admission already has the requested status': 'already_decided',
    }
    this.admissionConflict = status === 409 ? safeAdmissionReasons[payload?.message] || null : null
    this.goldValidationError = status === 422 ? goldValidationMessage(payload, INVOICE_FIELDS) : null
    const goldConflicts = {
      'Annotator already submitted different evidence': '当前账号已有不同标注，请保存为独立修订草稿。',
      'Gold revision source snapshot changed': '来源标注已变化。您的输入仍保留，请核对最新来源后再保存修订。',
      'Gold revision source is frozen': '来源已冻结，不能使用未冻结草稿修订入口。',
      'Gold case binding is fixed': '当前 Gold 的版本绑定已固定，不能更改模板组或版本。',
      'Gold case already has two annotators': '当前记录已有两份标注，请选择来源并保存独立修订草稿。',
    }
    this.goldConflict = status === 409 ? goldConflicts[payload?.message] || null : null
    const sourceValidationReasons = {
      'reviewed_source.structure_unverified': '所选值框与标签的结构关联未通过校验，请选择已验证的关联值框。',
      'reviewed_source.reviewed_value_mismatch': '所选值框与已审核值不一致，请核对当前来源。',
      'reviewed_source.source_conflict': '当前来源存在真实冲突，不能通过框选解除。',
      'reviewed_source.source_conflict_unresolved': '旧冲突缺少完整来源引用，暂不能确认或排除，请核对保存证据。',
    }
    const sourceRevalidationReasons = {
      'Source revision reason is required': '请填写非空的来源修订原因，已选框仍保留。',
      'Source revision target field does not match the reviewed field': '所选目标字段与当前案例不一致，请重新读取案例后核对。',
      'Selected label reference is not the saved label box': '所选标签框不属于当前保存观察，请重新核对标签框。',
      'Selected OCR value box is not part of the saved evidence': '所选值框未在当前保存证据中找到，请刷新来源后核对；当前输入仍保留。',
      'A non-empty reviewed value and OCR value box are required': '空审核值或空 OCR 框不能形成正向来源，请核对当前案例。',
      'Selected OCR value does not match the reviewed value': '所选值框与已保存审核值不一致；来源修订不能更改审核值，请核对或使用独立值更正。',
      'Corrected value does not match the Schema field': '更正值不符合当前字段类型，请核对日期、金额或文字格式。',
      'Corrected value must change the reviewed value': '更正值与原审核值相同，无需重复保存。',
      'Selected OCR value box does not match the corrected value': '所选保存 OCR 框与更正值不一致，请核对或取消可选框。',
      'Evidence ID and OCR reference must be supplied together': '来源观察与 OCR 值框引用必须同时有效。',
      'Evidence observation was not saved for this Run': '所选观察不属于当前 Run 保存证据。',
      'Source evidence snapshot changed': '数据已发生变化：来源证据快照更新，输入仍保留，请读取最新状态后重新核对。',
      'A different immutable value revision already exists': '该案例已有另一份独立更正，请查看新案例；不能覆盖已保存更正。',
      'Source Run must be completed before value revision': '原 Run 尚未完成，当前不能保存独立值更正。',
      'Source revalidation catalog and semantic index differ': '有效字段目录与语义索引版本不一致，请先完成对应索引的构建和受控发布。',
      'Source revalidation active semantic index unavailable': '当前没有有效的活动字段语义索引。别名撤销或锁定可能使旧索引失效；请在版本治理核对失效原因，构建并受控发布新版本后再校验，无需重新提取。',
      'Source revalidation catalog incomplete': '有效字段目录不完整，当前无法重校验。',
      'Source revalidation saved OCR missing': '缺少保存的完整 OCR，无法重新计算来源关联。',
      'Source revalidation requires an approved non-empty example': '仅有效、已批准且非空的案例可重新校验来源。',
      'Source revalidation saved result unavailable': '原始 Run 或原件不可用，无法重新校验。',
    }
    const sourcePrefix = 'Source evidence validation blocked: '
    this.sourceConflict = status === 409 && payload?.message?.startsWith(sourcePrefix)
      ? sourceValidationReasons[payload.message.slice(sourcePrefix.length)] || '所选来源未通过证据校验，请核对值框、范围和冲突。'
      : null
    if ([400, 409, 422].includes(status) && sourceRevalidationReasons[payload?.message]) {
      this.sourceConflict = sourceRevalidationReasons[payload.message]
    }
    const reviewBindingReasons = {
      'Selected OCR reference does not match the reviewed value': '所选值框文字与本次审核值不一致。可核对后“采用框内值”；若是多框合并或 OCR 文字有误，可“清除选框，保留文字更正”，重新确认字段后保存。来源资格仍需独立复核。',
      'Selected OCR association does not match the reviewed value': '所选关联未通过值及结构校验。请核对标签、值框和本次审核值；也可“清除选框，保留文字更正”后保存，来源资格继续待复核。输入仍保留。',
      'Selected OCR reference conflicts with the reviewed field': '所选观察存在角色冲突，或该字段为空，不能绑定此值框。请检查目标字段和来源范围。',
      'Selected OCR box is already assigned to a different field': '该值框已被其他字段有效绑定，不能共享。请核对其他字段关联；不要重复提交同一值框。',
      'Selected OCR reference is outside the saved current scope': '所选值框不属于当前保存证据范围，请重新选择当前 Run 的值框。',
    }
    if (status === 422 && reviewBindingReasons[payload?.message]) this.sourceConflict = reviewBindingReasons[payload.message]
    this.fieldErrors = fieldErrors
    this.traceId = traceId
    const publicationConflicts = {
      'Accuracy publication acceptance required': TEXT_ENUM_LABELS['Accuracy publication acceptance required'],
      'Paired publication required for published index changes': '已有正式发布组合，不能单独切换字段或案例索引。请到字段目录的发布进度，完成配套案例索引、组合验收及受控切换。',
      'Accuracy publication runtime changed': '验收记录绑定的运行版本与当前要求不一致，请到字段目录的发布进度核对固定版本；不要更改 checksum 或覆盖旧验收。',
    }
    this.publicationConflict = status === 409 ? publicationConflicts[payload?.message] || null : null
    this.recovery = code === 'request_timeout'
      ? '服务响应较慢，请稍后重试。'
      : RECOVERY_MESSAGES[status] || '请检查输入后重试；若问题持续，请使用技术关联标识排查。'
  }
}

export function errorFeedback(error) {
  if (!(error instanceof ApiError)) {
    return { message: '操作未完成，请稍后重试。', traceId: null }
  }
  const trace = error.traceId ? ` 技术关联标识：${error.traceId}` : ''
  if (error.publicationConflict) return { message: `${error.publicationConflict}${trace}`, traceId: error.traceId }
  if (error.sourceConflict) return { message: `${error.sourceConflict}${trace}`, traceId: error.traceId }
  return { message: `${error.message}。${error.recovery}${trace}`, traceId: error.traceId }
}

function serializeWriteBody(body) {
  if (!(body instanceof FormData)) return JSON.stringify(body ?? null)
  return JSON.stringify(Array.from(body.entries(), ([key, value]) => [
    key,
    typeof value === 'string'
      ? value
      : { name: value.name, size: value.size, type: value.type, lastModified: value.lastModified },
  ]))
}

async function writeFingerprint(path, method, body) {
  const source = `${method.toUpperCase()}\n${path}\n${serializeWriteBody(body)}`
  const bytes = new TextEncoder().encode(source)
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  return Array.from(new Uint8Array(digest), (item) => item.toString(16).padStart(2, '0')).join('')
}

function cachedWriteKey(fingerprint) {
  const entry = retryableWriteKeys.get(fingerprint)
  if (entry && entry.expiresAt > Date.now()) return entry.key
  retryableWriteKeys.delete(fingerprint)
  const key = crypto.randomUUID()
  retryableWriteKeys.set(fingerprint, { key, expiresAt: Date.now() + WRITE_KEY_TTL_MS })
  return key
}

function queryString(params = {}) {
  const query = new URLSearchParams()
  Object.entries(params).forEach(([key, value]) => {
    if (value === null || value === undefined || value === '') return
    if (Array.isArray(value)) value.forEach((item) => query.append(key, item))
    else query.set(key, String(value))
  })
  const text = query.toString()
  return text ? `?${text}` : ''
}

export async function apiRequest(path, options = {}) {
  const {
    timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
    signal: externalSignal,
    responseType = 'json',
    ...fetchOptions
  } = options
  publishRequestActivity(1)
  const timing = beginRequestTiming(path, fetchOptions.method || 'GET')
  let responseStatus = null
  let outcome = 'error'
  const controller = new AbortController()
  let timedOut = false
  let removeAbortListener = null
  const timeout = Number.isFinite(timeoutMs) && timeoutMs > 0
    ? timeoutMs
    : DEFAULT_REQUEST_TIMEOUT_MS
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort(externalSignal.reason)
    else {
      const abort = () => controller.abort(externalSignal.reason)
      externalSignal.addEventListener('abort', abort, { once: true })
      removeAbortListener = () => externalSignal.removeEventListener('abort', abort)
    }
  }
  const timer = timeoutMs === null ? null : setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeout)
  try {
    let response
    let token
    try {
      const maybeToken = accessToken()
      token = maybeToken ? await maybeToken : null
      timing.mark('auth')
      response = await fetch(path, {
        ...fetchOptions,
        headers: token
          ? { ...fetchOptions.headers, Authorization: `Bearer ${token}` }
          : fetchOptions.headers,
        signal: controller.signal,
      })
      responseStatus = response.status
      timing.mark('headers')
    } catch {
      if (timedOut) {
        throw new ApiError(0, 'request_timeout', '请求超时，请稍后重试', null, {})
      }
      throw new ApiError(0, 'network_unavailable', '无法连接服务端', null, {})
    }
    if (response.ok && responseType === 'blob') {
      const blob = await response.blob()
      timing.mark('body')
      outcome = 'ok'
      return blob
    }
    let payload = null
    try { payload = await response.json() }
    catch {
      if (response.ok && response.status !== 204) {
        throw new ApiError(0, 'response_unreadable', '响应未完整读取，操作结果待确认，请先查询原记录', null, {})
      }
    }
    timing.mark('body')
    if (response.status === 401 && token && typeof window !== 'undefined') {
      window.dispatchEvent(new Event('invoice:auth-expired'))
    }
    if (!response.ok) {
      outcome = 'http_error'
      const code = payload?.code || `http_${response.status}`
      const message = STATUS_MESSAGES[response.status] || '请求处理失败'
      const fieldErrors = requestValidationFields(payload)
      throw new ApiError(
        response.status,
        code,
        message,
        payload,
        fieldErrors,
        response.headers.get('x-trace-id'),
      )
    }
    outcome = 'ok'
    return payload
  } finally {
    if (timer !== null) clearTimeout(timer)
    removeAbortListener?.()
    timing.finish(responseStatus, outcome === 'ok' ? outcome
      : timedOut ? 'timeout' : controller.signal.aborted ? 'cancelled' : outcome)
    publishRequestActivity(-1)
  }
}

export function get(path, params, options = {}) {
  return apiRequest(`${path}${queryString(params)}`, options)
}

export function getBlob(path, signal) {
  return apiRequest(path, { signal, responseType: 'blob', timeoutMs: 30000 })
}

export async function write(
  path,
  { method = 'POST', body, headers = {}, timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS, signal, idempotencyKey } = {},
) {
  const fingerprint = await writeFingerprint(path, method, body)
  const requestKey = idempotencyKey || cachedWriteKey(fingerprint)
  const requestHeaders = {
    ...headers,
    'Idempotency-Key': requestKey,
  }
  const options = { method, headers: requestHeaders }
  if (body instanceof FormData) options.body = body
  else if (body !== undefined) {
    requestHeaders['Content-Type'] = 'application/json'
    options.body = JSON.stringify(body)
  }
  try {
    const result = await apiRequest(path, { ...options, timeoutMs, signal })
    retryableWriteKeys.delete(fingerprint)
    return result
  } catch (error) {
    if (!(error instanceof ApiError) || ![0, 429, 503].includes(error.status)) {
      retryableWriteKeys.delete(fingerprint)
    }
    throw error
  }
}

export function safeText(value, maxLength = 80) {
  if (value === null || value === undefined || value === '') return '未记录'
  const text = typeof value === 'string' ? value : JSON.stringify(value)
  return text.length > maxLength ? `${text.slice(0, maxLength)}...` : text
}

export function fullText(value) {
  if (value === null || value === undefined || value === '') return '未记录'
  return typeof value === 'string' ? value : JSON.stringify(value)
}

export function formatDate(value) {
  if (!value) return '未记录'
  if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  const two = (part) => String(part).padStart(2, '0')
  return `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())} ${two(date.getHours())}:${two(date.getMinutes())}:${two(date.getSeconds())}`
}

export function formatCalendarDate(value) {
  if (value === null || value === undefined || value === '') return '未记录'
  if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts(date).map(({ type, value: part }) => [type, part]))
  return `${parts.year}-${parts.month}-${parts.day}`
}

export function formatInvoiceDate(value) {
  if (value === null || value === undefined || value === '') return '未记录'
  const text = String(value)
  const match = /^(\d{4}-\d{2}-\d{2})(?:$|T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$)/.exec(text)
  return match ? match[1] : text
}

export function formatFieldValue(fieldPath, value) {
  if (value === null) return '空值（NULL）'
  if (value === undefined || value === '') return '未记录'
  if (fieldPath === 'invoice_date' || fieldPath === 'bookkeeping_datetime') {
    return formatInvoiceDate(value)
  }
  return fullText(value)
}

export function formatScore(value) {
  return Number.isFinite(Number(value)) ? Number(value).toFixed(3) : 'N/A'
}
