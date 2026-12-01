import { DEFAULT_REQUEST_TIMEOUT_MS, get, getBlob, write } from './client.js'

const memory = '/api/v1/memory'
const semantics = '/api/v1/field-semantics'
const CATALOG_READ_TIMEOUT_MS = 15000
const CATALOG_SNAPSHOT_TIMEOUT_MS = 180000
const aliasAnnotations = `${semantics}/annotations`
const evaluations = '/api/v1/evaluations'
const training = '/api/v1/training/jobs'
const promotion = '/api/v1/model-promotion'
const transactions = '/api/v1/transactions'

export const governanceApi = {
  sourceEvidence: (id) => get(`${memory}/examples/${encodeURIComponent(id)}/source-evidence`),
  revalidateSourceEvidence: (id, body) => write(`${memory}/examples/${encodeURIComponent(id)}/source-revalidations`,
    { body, timeoutMs: 120_000 }),
  reviseSourceEvidence: (id, body) => write(`${memory}/examples/${encodeURIComponent(id)}/source-evidence-revisions`, { body }),
  reviseReviewedValue: (id, body) => write(`${memory}/examples/${encodeURIComponent(id)}/value-revisions`, { body }),
  aliasSources: (offset = 0) => get(`${aliasAnnotations}/sources`, { offset, limit: 30 }),
  aliasSource: (runId) => get(`${aliasAnnotations}/sources/${encodeURIComponent(runId)}`),
  aliasPage: (runId, page) => getBlob(`${aliasAnnotations}/sources/${encodeURIComponent(runId)}/pages/${page}`),
  aliasOcr: (runId, page) => get(`${aliasAnnotations}/sources/${encodeURIComponent(runId)}/pages/${page}/ocr`),
  aliasLabels: (runId) => get(`${aliasAnnotations}/sources/${encodeURIComponent(runId)}/labels`),
  submitAliasLabel: (runId, body) => write(`${aliasAnnotations}/sources/${encodeURIComponent(runId)}/labels`, { body }),
  requestAliasSuggestions: (runId) => write(`${aliasAnnotations}/sources/${encodeURIComponent(runId)}/suggestions`),
  aliasSuggestionJob: (jobId) => get(`${aliasAnnotations}/jobs/${encodeURIComponent(jobId)}`),
  admissions: (params, options = {}) => get(`${memory}/admissions`, params, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  admission: (id, options = {}) => get(`${memory}/admissions/${encodeURIComponent(id)}`, undefined, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  decideAdmission: (id, action, reason, expectedRevision) => write(
    `${memory}/admissions/${encodeURIComponent(id)}/${action}`,
    { body: { reason, expected_revision: expectedRevision }, timeoutMs: 30_000 },
  ),
  decideAdmissions: (action, reason, items) => write(
    `${memory}/admissions/batch/${action}`,
    { body: { reason, items }, timeoutMs: 120_000 },
  ),
  examples: (params, options = {}) => get(`${memory}/examples`, params, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  example: (id, options = {}) => get(`${memory}/examples/${encodeURIComponent(id)}`, undefined, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  exampleProjections: (id, params, options = {}) => get(
    `${memory}/examples/${encodeURIComponent(id)}/projections`,
    params,
    { timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS, ...options },
  ),
  disableExample: (id, reason) => write(`${memory}/examples/${encodeURIComponent(id)}/disable`, { body: { reason } }),
  fieldSemantics: (params, options = {}) => get(semantics, params, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  catalogVersions: () => get(`${semantics}/catalogs`, undefined, { timeoutMs: CATALOG_READ_TIMEOUT_MS }),
  catalogPublicationOverview: () => get(`${semantics}/catalog-publications/overview`, undefined, { cache: 'no-store', timeoutMs: CATALOG_READ_TIMEOUT_MS }),
  catalogPublications: () => get(`${semantics}/catalog-publications`, undefined, { cache: 'no-store', timeoutMs: CATALOG_READ_TIMEOUT_MS }),
  catalogPublication: (id) => get(`${semantics}/catalog-publications/${encodeURIComponent(id)}`, undefined, { cache: 'no-store', timeoutMs: CATALOG_READ_TIMEOUT_MS }),
  previewCatalogPublication: (versions, options = {}) => write(`${semantics}/catalog-publications/preview`, { body: { source_versions: versions, ...options }, timeoutMs: CATALOG_SNAPSHOT_TIMEOUT_MS }),
  previewLatestCatalogPublication: (options) => write(`${semantics}/catalog-publications/preview-latest`, { ...(options ? { body: options } : {}), timeoutMs: CATALOG_SNAPSHOT_TIMEOUT_MS }),
  checkCatalogGovernance: (id, body) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/governance-check`, { body, timeoutMs: 180000 }),
  createCatalogPublication: (body, key) => write(`${semantics}/catalog-publications`, { body, idempotencyKey: key, timeoutMs: CATALOG_SNAPSHOT_TIMEOUT_MS }),
  prepareCatalogPublication: (id) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/prepare`, { timeoutMs: 120000 }),
  projectCatalogPublication: (id) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/project`, { timeoutMs: 180000 }),
  previewPublicationValidation: (id, body) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/validation-preview`, { body, timeoutMs: 120000 }),
  confirmPublicationCost: (id, body) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/cost-confirmation`, { body, timeoutMs: null }),
  attachPublicationAcceptance: (id, body) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/acceptance`, { body, timeoutMs: null }),
  activateCatalogPublication: (id) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/activate`, { timeoutMs: null }),
  recoverCatalogPublication: (id) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/recover`, { timeoutMs: null }),
  issueCatalogPublication: (id, body) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/issue`, { body, timeoutMs: null }),
  preparePublicationCases: (id) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/prepare-cases`, { timeoutMs: null }),
  projectPublicationCases: (id) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/project-cases`, { timeoutMs: 180000 }),
  previewCaseProjectionRecovery: (id, body = {}) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/case-recovery-preview`, { body, timeoutMs: 120000 }),
  recoverCaseProjections: (id, body) => write(`${semantics}/catalog-publications/${encodeURIComponent(id)}/case-recovery`, { body, timeoutMs: 120000 }),
  catalogImpact: (version) => get(`${semantics}/catalogs/${encodeURIComponent(version)}/impact`, undefined, { cache: 'no-store' }),
  discardCatalog: (version, body) => write(`${semantics}/catalogs/${encodeURIComponent(version)}/discard`, { body }),
  previewCatalogMerge: (sourceVersions) => write(`${semantics}/catalogs/merge-preview`, {
    body: { source_versions: sourceVersions },
  }),
  mergeCatalogs: (body) => write(`${semantics}/catalogs/merge`, { body }),
  conflicts: (params, options = {}) => get(`${semantics}/conflicts`, params, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  decideConflict: (id, action, body) => write(
    `${semantics}/conflicts/${encodeURIComponent(id)}/${action}`,
    { body, timeoutMs: 30_000 },
  ),
  decideAlias: (id, action, reason, expectedRevision) => write(
    `${semantics}/aliases/${encodeURIComponent(id)}/${action}`,
    { body: { reason, expected_revision: expectedRevision } },
  ),
  decideCatalogAlias: (id, action, reason) => write(
    `${semantics}/catalog-aliases/${encodeURIComponent(id)}/${action}`,
    { body: { reason } },
  ),
  rebuildIndex: (body) => write(`${memory}/indexes/rebuild`, { body }),
  indexes: () => get(`${memory}/indexes`),
  index: (version, { summaryOnly = false } = {}) => get(
    `${memory}/indexes/${encodeURIComponent(version)}`,
    summaryOnly ? { summary_only: true } : undefined,
    { timeoutMs: summaryOnly ? DEFAULT_REQUEST_TIMEOUT_MS : 120000 },
  ),
  exampleIndexHealth: (version) => get(
    `${memory}/indexes/${encodeURIComponent(version)}/health`,
    undefined,
    { timeoutMs: 30000, cache: 'no-store' },
  ),
  projectIndex: (version, limit = 4) => write(
    `${memory}/indexes/${encodeURIComponent(version)}/project`,
    { body: { limit }, timeoutMs: 180000 },
  ),
  activateIndex: (version, acceptanceReference) => write(
    `${memory}/indexes/${encodeURIComponent(version)}/activate`,
    { body: { acceptance_reference: acceptanceReference }, timeoutMs: 180000 },
  ),
  issueMemoryAccuracy: (version, body) => write(
    `${memory}/indexes/${encodeURIComponent(version)}/accuracy-acceptance`,
    { body, timeoutMs: 120000 },
  ),
  previewMemoryAccuracy: (version, body) => write(
    `${memory}/indexes/${encodeURIComponent(version)}/accuracy-validation-previews`,
    { body, timeoutMs: 180000 },
  ),
  startMemoryAccuracy: (version, body) => write(
    `${memory}/indexes/${encodeURIComponent(version)}/accuracy-validations`,
    { body, timeoutMs: 120000 },
  ),
  retryMemoryAccuracy: (version, body) => write(
    `${memory}/indexes/${encodeURIComponent(version)}/accuracy-validation-retries`,
    { body, timeoutMs: 180000 },
  ),
  memoryAccuracyValidation: (version, reference = null, options = {}) => get(
    `${memory}/indexes/${encodeURIComponent(version)}/accuracy-validation`,
    reference ? { preview_object_id: reference.object_id, preview_checksum: reference.checksum } : undefined,
    { cache: 'no-store', timeoutMs: 120000, ...options },
  ),
  rebuildFieldSemanticIndex: (body) => write(`${semantics}/indexes/rebuild`, { body }),
  fieldSemanticIndexes: () => get(`${semantics}/indexes`),
  fieldSemanticIndex: (version) => get(
    `${semantics}/indexes/${encodeURIComponent(version)}`,
    undefined,
    { timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS },
  ),
  fieldSemanticIndexHealth: (version) => get(
    `${semantics}/indexes/${encodeURIComponent(version)}/health`,
    undefined,
    { timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS },
  ),
  projectFieldSemanticIndex: (version, limit = null) => write(
    `${semantics}/indexes/${encodeURIComponent(version)}/project`,
    { body: { limit } },
  ),
  activateFieldSemanticIndex: (version, acceptanceReference = null, reason = null) => write(
    `${semantics}/indexes/${encodeURIComponent(version)}/activate`,
    { body: { acceptance_reference: acceptanceReference, reason: reason || null } },
  ),
  issueCatalogAccuracy: (version, body) => write(
    `${semantics}/indexes/${encodeURIComponent(version)}/accuracy-acceptance`,
    { body, timeoutMs: 120000 },
  ),
  previewCatalogAccuracy: (version, body) => write(
    `${semantics}/indexes/${encodeURIComponent(version)}/accuracy-validation-previews`,
    { body, timeoutMs: 30000 },
  ),
  startCatalogAccuracy: (version, body) => write(
    `${semantics}/indexes/${encodeURIComponent(version)}/accuracy-validations`,
    { body, timeoutMs: 120000 },
  ),
  retryCatalogAccuracy: (version, body) => write(
    `${semantics}/indexes/${encodeURIComponent(version)}/accuracy-validation-retries`,
    { body, timeoutMs: 180000 },
  ),
  catalogAccuracyValidation: (version, reference = null, options = {}) => get(
    `${semantics}/indexes/${encodeURIComponent(version)}/accuracy-validation`,
    reference ? { preview_object_id: reference.object_id, preview_checksum: reference.checksum } : undefined,
    { cache: 'no-store', ...options },
  ),
  ocrMetrics: (options = {}) => get(`${memory}/ocr-metrics`, undefined, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  evaluation: (id, options = {}) => get(`${memory}/evaluations/${encodeURIComponent(id)}`, undefined, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  effectivenessOverview: (params, options = {}) => get(`${memory}/effectiveness/overview`, params, options),
  effectivenessStages: (params, options = {}) => get(`${memory}/effectiveness/stages`, params, options),
  effectivenessScenarios: (params, options = {}) => get(`${memory}/effectiveness/scenarios`, params, options),
  effectivenessRun: (id, options = {}) => get(`${memory}/effectiveness/runs/${encodeURIComponent(id)}`, undefined, options),
  modelCallOverview: (params, options = {}) => get('/api/v1/model-effectiveness/overview', params, options),
  modelCallEvents: (params, options = {}) => get('/api/v1/model-effectiveness/events', params, options),
  modelDecisions: (params, options = {}) => get('/api/v1/model-effectiveness/decisions', params, options),
  goldCase: (documentId) => get(`${memory}/gold/${encodeURIComponent(documentId)}`),
  frozenGoldGroups: () => get(`${memory}/gold/frozen/groups`),
  frozenGoldDetail: (documentId) => get(`${memory}/gold/${encodeURIComponent(documentId)}/frozen`),
  draftGoldRevision: (documentId, body) => write(`${memory}/gold/${encodeURIComponent(documentId)}/revisions`, { body }),
  goldSources: (params = {}) => get(`${memory}/gold/sources`, params),
  goldSource: (documentId) => get(`${memory}/gold/${encodeURIComponent(documentId)}/source`),
  goldPage: (documentId, page) => getBlob(`${memory}/gold/${encodeURIComponent(documentId)}/pages/${page}`),
  goldComparison: (documentId) => get(`${memory}/gold/${encodeURIComponent(documentId)}/comparison`),
  submitGoldAnnotation: (documentId, body) => write(`${memory}/gold/${encodeURIComponent(documentId)}/annotations`, { body }),
  reviseGoldDraft: (documentId, body) => write(`${memory}/gold/${encodeURIComponent(documentId)}/draft-revisions`, { body }),
  adjudicateGold: (documentId, fieldChoices, read) => write(`${memory}/gold/${encodeURIComponent(documentId)}/adjudication`, { body: { field_choices: fieldChoices, document_checksum: read.document_checksum, annotation_checksums: read.annotation_checksums } }),
  createMemoryBenefitJob: (documentIds, indexVersion = null) => write(`${evaluations}/memory-benefit-jobs`, { body: { document_ids: documentIds, ...(indexVersion ? { index_version: indexVersion } : {}) } }),
  audits: (params, options = {}) => get(`${memory}/audits`, params, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  evaluationJobs: (params, options = {}) => get(`${evaluations}/jobs`, params, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  evaluationJob: (id, options = {}) => get(`${evaluations}/jobs/${encodeURIComponent(id)}`, undefined, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  trainingJob: (id, options = {}) => get(`${training}/${encodeURIComponent(id)}`, undefined, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    ...options,
  }),
  cancelTrainingJob: (id, reason) => write(
    `${training}/${encodeURIComponent(id)}/cancel`,
    { body: { reason } },
  ),
  retryTrainingJob: (id) => write(`${training}/${encodeURIComponent(id)}/retry`, { body: {} }),
  createPromotionCandidate: (body) => write(promotion, { body }),
  promotionCandidate: (id, options = {}) => get(`${promotion}/${encodeURIComponent(id)}`, undefined, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS, ...options,
  }),
  approvePromotionCandidate: (id, body) => write(
    `${promotion}/${encodeURIComponent(id)}/approve`,
    { body },
  ),
  rejectPromotionCandidate: (id, body) => write(
    `${promotion}/${encodeURIComponent(id)}/reject`,
    { body },
  ),
  rollbackPromotionCandidate: (id, body) => write(
    `${promotion}/${encodeURIComponent(id)}/rollback`,
    { body },
  ),
  analyzeTransaction: (runId) => write(
    `${transactions}/candidates/analyze`,
    { body: { run_id: runId } },
  ),
  transactionCandidate: (id, options = {}) => get(`${transactions}/candidates/${encodeURIComponent(id)}`, undefined, {
    timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS, ...options,
  }),
  reviewTransaction: (id, body) => write(
    `${transactions}/candidates/${encodeURIComponent(id)}/review`,
    { body },
  ),
}
