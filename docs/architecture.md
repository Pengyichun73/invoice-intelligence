# Architecture

2026-12-10 工程收尾批次 `20261210-040230-0769e2` 已完成 28 个隔离场景。真实 PostgreSQL／检查点、对象存储、身份与派生索引参与验收，模型及 OCR 使用隔离 Stub。两库恢复摘要、160 份合成对象、索引重建、身份读取与不重复执行均通过；收尾原库基线一致、执行期间源码不变、隔离应用全部停止。此结论不覆盖 C7 真实收益或新版本部署。

混合 PostgreSQL 适配器对 `psql`、`pg_dump` 和 `pg_restore` 显式使用 `--no-password`，避免无人值守命令因缺少管理账号的私有 pgpass 项而等待交互输入。管理连接和应用测试账号分别绑定；凭据文件仅保存在私有运行目录，不进入源码或报告。归档失败结果保留，重新执行前必须确认尚未创建恢复目标，禁止覆盖已有恢复库。

隔离补偿探针的命令等待为 3600 秒，以覆盖混合 PostgreSQL 下完整来源核验、失败补偿和显式重试。若命令超时而业务已经完成，续跑只读取原发布的初次回滚、原组合恢复、第二次激活和目标核验四组精确阶段凭证，重验目标的完整活动依赖与运行一致性，再复读凭证；任何缺失、引用不符、仍暂停或存在在途工作均拒绝通过。不补写发布事实，不重复注入故障；原超时报告独立保留。

隔离验收的旧 Worker 探针复用真实执行入口，在进入注入的 Runner 前仍加载并核验发布绑定。混合 PostgreSQL 路径的此项前置操作不适用纯内存探针的 20 秒等待；当前入口等待为 600 秒，外层执行命令为 900 秒。旧租约不得提交状态、结果或审核事实，以及替代租约接管的断言保持。验收控制器失联时，先确认进程退出和隔离队列终态，再停止本批应用、比较原库基线、保留旧锁后续接；不重启共享依赖或修改正式业务事实。

隔离发布维护恢复在控制器持有批次独占锁、登记 API 已停止且无自动重启时运行一次性维护进程。该进程承担 API 协议角色，实际 Worker 提供其各自心跳；从既有配对完成凭证核对目标、前序引用、无切换锁和无回滚记录，再完整验证活动组合，复读事实后写入带维护 actor 的 `switch_verified`，交由原 `recover` 完成与恢复入口。不重做切换、不改验收正文；不向业务 API 开放绕过未知执行者保护的参数。

共享验收支持显式混合拓扑。指定隔离镜像与私有 pgpass 后，执行器通过一次性 API 容器读取原库基线，通过固定 SSH 端口操作批次 PostgreSQL，并将同一批次适配器传入恢复场景。隔离 API 就绪后再启动 Worker，避免首次检查点迁移并发。测试 Realm 单独使用回环前端地址，JWKS 通过隔离网关读取。

共享验收执行器读取同一份停止标志计算基线摘要，要求原提取队列显式返回计数。续跑已准备目录时，先复读并比较原库基线及停止标志，再启动隔离进程；读取失败或基线变化即停止。

2026-12-09 第六轮只读预检返回 `dependency_inventory_unavailable`。本次未核验运行拓扑、Worker 消费或联合恢复；混合拓扑适配器的离线验证与真实运行结论分别记录在[轮次计划](optimization/remaining-work-plan-2026-12-08.md)。

`knowledge_abc.summarize_saved` 在已有版本绑定和参考资格检查之后，按字段汇总清单声明原件、模板、供应商隔离的配对判断。记忆效果页本机读取报告，按每组「清单案例数 × 所选字段数」显示覆盖与未评分范围。旧报告仅展示已有全样本诊断；导出文件不证明来源权威。字段候选明细来自原 Run 返回的绑定决定及 `association_candidates`。

发布摘要从发布详情的 `overview` 读取活动版本，从 `stages.prepare` 和 `stages.case_prepare` 读取目标。页面以外层发布状态解释切换结果，保留独立验收的签发事实。治理发布回滚后复用现有受控切换入口与确认框。

### 按 Run 查看处理进度

`GET /api/v1/runs/{run_id}/progress` 使用原件读取权限，先读取可信租户下的 Run，再读取该租户的最近队列任务和校验身份后的检查点摘要。新检查点只增加技术标记，用于区分已完成节点、后续节点、复核路由原因及实际汇总调用结果；不修改检查点数据库表。复核复用、跳过、调用尝试和收到响应在对应代码分支记录。API 不返回原始检查点、Prompt 或租约。模型事件单独沿用评估读取权限；窗口、权限、应用尝试和网关发送次数分别解释。进度面板在展开且运行未结束时串行轮询，关闭或离开页面时取消读取。

### 审核字段草稿与原件局部

单张与批量共用 `ReviewFieldEditor`。候选来自当前审核任务的字段、绑定及来源证据，写入当前字段的本地草稿；映射选择、原因、租约和提交快照仍由原审核表单维护。手工修改后丢弃已失效的撤回快照。`ReviewFieldCrop` 复用已加载的原件或子票页面，检查页码、坐标范围和实际像素尺寸；无法对应时提示查看整页。单张 PDF 继续使用整份文档预览。

### 发票待审列表与评估直达

待审列表复用 `GET /api/v1/reviews` 的状态筛选和游标。`own_submissions=true` 从可信上下文取操作者，在租户内按 Run 创建者或关联批次创建者查询。旧请求保持原查询范围。进入发票时只读现有 Run，领取和提交仍走独立写操作。评估路由通过 `evaluationRunId` 恢复只读报告，与提取 `runId` 分开。

## 2026-12-08 发布与停止模式

本批明确授权源码保存及既有前后端目标发布，完成后只停止发票所属本机与服务器服务。
更新脚本支持update -KeepStopped，通过--no-start部署当前镜像，不启动历史任务消费者；普通update契约保留。
不迁移或切换业务索引，C5／C7未验收能力继续单列。实际执行证据与回退口径见[发布说明](optimization/release-2026-12-08.md)。

## C3／C5离线代码补缺（2026-12-08，未启动服务）

运维层ReferenceFactAdapter只消费现有Document／Gold／ReviewedExample读取Port，校验权限、原件checksum、对象及前后事实快照，
输出既有ReferenceClaim并由bind_reference_reads重新校验ABCManifest；不写业务库、不创建Provider连接，不授予独立性或正式评分凭证。
HybridPostgresAdapter默认不执行，经显式注入将既有建库／备份路径指向固定SSH端口；仅当前批次测试库／角色和刚创建的_restore目标。
备份停服前统一核对应用DSN、Gateway、宿主发布端口、命名空间及Stub／内部网络，避免快照读本机、归档写远端的混用。
既有CLI运行门禁保留；业务Schema、API、Workflow与生产评分不变。范围与实际工程证据见[离线补缺报告](optimization/offline-reference-and-hybrid-design-2026-12-08.md)。
37项新增及173项关联通过；稳定轮次20261208-153628-437975：3256后端、266前端、双构建、lint及隔离浏览器通过，源码稳定。
global／business仍false；没有真实参考、PG工具、SSH、Realm或恢复验收。

## C7材料审查（2026-12-08，证据不足）

仅核对阶段工件、既有评估契约与已知本地入口，不新增执行器／API或读取真值。
C3声明核验不提供服务端权威，旧三变体不等于字段／案例A／B／C；没有可比且独立的参考交集就不产生正式分母。
正式收益／伤害／错误自动通过保留未知，而非0；业务与全局验收仍false，没有新推理或服务操作。
实际证据范围、当前未完成项及后续最小路径见[C7审查](optimization/c7-benefit-assessment-2026-12-08.md)。

## C6发布准备（2026-12-08，发布未执行）

仅整理当前Git差异、忽略的文档／测试元数据及私有源码快照，不改变Application依赖或运行状态。
C5当前混合拓扑贯通未完成，C6仍受原门禁约束；前端与Worker本地部署记录不能代表当前源码已上线。
发布须先同源码C5证据及G4范围，再API／显式Worker、前端／网关，继续既有离线构建与指纹保护。
实际保存与未完成项见[C6记录](optimization/c6-release-preparation-report-2026-12-08.md)；没有新构建、提交、推送或部署。

## C5贯通预检（2026-12-08，阶段未完成）

共享验收CLI在锁／prepare之前读取发票项目Docker元数据，核对精确归属、三库绑定、就绪与manual-only；
不输出Env／完整DSN。libpq query可改写连接目标，因此未审定query全部拒绝。--folder恢复同样执行当前预检。
当前实际为database-tunnel转发远端三库，旧本机PG建库／备份Adapter不适用，入口返回2并拒绝。
本轮只补运维保护，无业务API／Schema／Workflow／数据库变更，没有启停或贯通。实际混合Adapter、资源及G2／G3仍待落实。
范围、失败与回退见[C5报告](optimization/c5-middleware-report-2026-12-08.md)，不能将can_prepare当作实际连接或全局通过。
36项新增及107项关联通过；稳定工程轮次20261208-131736-142496：3219后端、266前端、双构建、lint及隔离浏览器通过，源码未变化。
真实中间件和恢复未执行，global／business仍false；下方为历史批次。

## C4准入列表批量治理读取（2026-12-08，未部署）

MemoryGovernanceService沿用准入分页，再按本页IDs调用ReviewedExampleRepository.get_many_for_governance；
SQLAlchemy实现限制可信租户及ID集合，去重保序、最多100个唯一ID分块，不按有效性或准入状态排除治理案例。
空页不装载，当前页缺失仍404；检索Scope／批准门禁和逐条写入规则不变，不增加缓存或公开API。
临时SQLite证实普通10／50／100条从11／51／101条SQL降为2条；来源核验内部SQL未测，未改并发或PG配置。
本批证据、工程结果及G2实测缺口见[C4报告](optimization/c4-performance-report-2026-12-08.md)。
18项新增及关联31项通过；稳定轮次20261208-125705-990560：3183后端、266前端、双构建、lint及隔离浏览器通过，源码稳定。
没有真实Provider／数据库／服务操作，global／business仍false；下方C3等为历史记录。

## C3离线A／B／C工具（2026-12-08，未部署）

scripts/knowledge_abc.py及evaluate_knowledge_abc.py只处理本地技术清单与已保存无值判断，不引入业务API或另一个推理流程。
复用18字段与既有限次数计数器，保留原MemoryBenefit三变体契约；模式因素、参考摘要和保存判断集合分别冻结。
源材料声明不能提供服务端审批或准确性凭证，正式评分分母为0；L2／L3仅有待授权计划，实时Adapter未实现。
检查点使用私有文件、单写者及原子替换，不写业务库或LangGraph Checkpointer，不自动恢复未知在途工作。
工具范围、命令、验证及未实现项见[C3交付](optimization/c3-knowledge-abc-report-2026-12-08.md)。
35项新增及关联83项通过；稳定轮次20261208-124305-950004：3165后端、266前端、双构建、lint及隔离浏览器通过，源码未变化。
真实参考库存扫描为0，来源与执行元数据权威未核验，global／business仍false；没有部署，不进入C4。

## C2完整绑定与Rerank（2026-12-08，未部署）

bind在读取active／pinned记录后再次验证tenant_id；错误租户来源在目录／Provider前阻断。
模型重评分仍不继承精确命中分数，但从同名批准别名恢复其匹配ID，以重算既有必需上下文门禁。
单次bind局部Rerank快照及权重阈值保持；新完整入口覆盖真实Catalog组合、候选过滤校验、评分与最终决定，外部I/O为Stub。
没有API、Entity、Schema、Workflow、数据库或部署变更；206项定向回归已通过，完整工程结果见[C2报告](optimization/c2-binding-report-2026-12-08.md)。
最新稳定工程轮次20261208-121516-849500：3130后端、266前端、双构建、lint及隔离浏览器通过，source_changed=false。
真实中间件、正式收益与部署未执行；下方C1等为先前版本记录。

## C1审核与准入恢复（2026-12-08，未部署）

前端decisionRecovery只保存会话级kind／资源引用／revision／动作，在发送前落盘，缺存储时拒绝写入。
OIDC认证恢复前延迟读取，临时失效停用但保留分区；显式登出或其他身份清理。分区不替代后端认证。
单张／批量审核及准入消费共享记录；断连、无效回执、submitted或未变化资源保持未知，不自动重发。
完整回执校验目标与revision；读回其他人／后台造成的变化不归因于原请求，用户核对后才解除保护。
API Client成功非204正文读取失败显式报告未知；后端API／Service／Repository／Workflow／Schema未修改。
当前分层验证和剩余契约边界见[C1交付](optimization/c1-recovery-report-2026-12-08.md)。
最新稳定轮次20261208-115205-290149：3081后端、266前端、双构建、lint及隔离浏览器通过，源码指纹稳定。
global及业务验收仍false，实际PG／公网／账号及部署没有执行；下方3080项等为此前版本记录。

## 剩余工作执行边界（2026-12-08，计划）

[分步计划](optimization/remaining-work-plan-2026-12-08.md)将剩余工作拆为恢复、完整bind回归、
A／B／C评估工具、性能取证、共享中间件及联合恢复、发布和正式评分；本轮未实施这些批次。
仍复用现有Service／Port／Repository、评估与手动脚本，不增加Graph、评估平台或完整基础设施。
特别保留：revision变化不证明本次提交成功、现有三变体不等于A／B／C、本地PG备份假设不能直接用于当前远端三库。
实际环境、外部费用和部署分别设门禁，代码工程通过不替代真实业务或生产验收。

## 视觉主值与辅助异值（2026-12-08，未部署）

本轮修正legacy _ocr_signal：复用Domain字段规范化逐项比较当前主值与全部已接受OCR候选，
不使用最大模糊相似度裁定一致，不允许另一个视觉候选掩盖主值差异。集中多源比较保持原实现。
前端共享OCRAuxiliaryNote消费既有比较／观察／审核证据，在单张、批量及总览字段旁展示辅助原文；
视觉／人工主值不替换，格式等价依服务端规则，缺失OCR不单独阻断，实际冲突仍保留原审核门禁。
无Schema／Workflow／权限／公开API改动，无新Provider、持久化或基础设施。
稳定工程轮次20261208-110848-522116：3080后端、255前端、双构建、lint及隔离浏览器通过；
R9三项合成标准通过，源码未变化；没有部署或真实业务／中间件验收。
最新验证及边界见[视觉主值与OCR提示](optimization/ocr-visual-priority-2026-12-08.md)。
下节3061项及R9阻断为修正前历史证据，不能覆盖本次修正后的独立记录。

## 最新工程核验（2026-12-08，尚未部署）

当前增量已按本轮授权执行工程验证：3061后端、251前端、双构建、lint及隔离浏览器通过，源码指纹稳定。
NotificationCenter新增提示非交互区域的点击穿透，解决常驻警告遮挡窄屏工作台；关闭与动作按钮保留交互。
run-acceptance接入optimization-browser及新定向用例，指纹包含实际被忽略的测试源码，保留原严格报告字段。
R9探针与工程passed分开：旧OCR consistency信号2条合成反例不符合正确性要求，整体仍blocked_correctness_r9。
没有调整比较规则、阈值、Schema、Workflow、权限或API；模型／数据库／容器／真实业务与部署未执行。
最新证据见[执行报告](optimization/engineering-acceptance-2026-12-08.md)和[计划性验收](optimization/acceptance-flow-2026-12-08.md)。
下方Phase 1–8未验证说明保留各阶段交付时历史状态，不覆盖此处新的工程证据，也不能据工程结果声称业务／生产通过。

## 当前优化收口边界（2026-12-08）

Phase 8已进行授权范围内静态收口；Phase 1–7不是整体工程／业务验收通过，也尚未部署本轮改动。
当前事实以[收口报告](optimization/phase-8-report.md)与[实施进度](optimization/progress.md)为准；
下方各阶段是日期限定的历史实现记录，不能用其“下一阶段”或更早测试结果覆盖当前状态。
本轮只补ExtractionWorkbench异步返回／异常后的runGeneration检查，清理未使用引用与准入临时冗余字段；
manage-intelligence的Worker-only启停强制显式ComposeFile，不默用本地模式重建公网Worker。
Schema、Workflow、权限、API与持久化契约不变，没有新增依赖或模型请求。
未运行测试／构建／脚本或服务，不从静态检查推断行为、性能和恢复已经通过。

## Phase 7运行选择与恢复边界（2026-12-08，未验证／未部署）

runtime-workloads.ps1是只返回现有Worker名的纯配置叶模块，由manage-intelligence和Start-InvitedPublicAccess复用。
Workload默认standard保留原范围，daily／governance／evaluation只选择本次启动的Worker，不自动停止其他服务。
原Compose、bootstrap和三库／Milvus／对象存储／身份依赖保持，不新增Profile或拓扑。
manage新增显式start-workers／stop-workers与白名单WorkerServices；启动no-deps／no-build／pull never，
不自动迁移或拉起依赖，当前模式Compose由维护者明确指定；停止保留原队列、租约和数据卷。
默认start仍保留既有migration依赖，Workload不是只读或零数据库写入模式。
删除旧host OCR排他检查，将IncludeOcr放在主Compose网络创建后；原GPU→CPU有限回退、只读模型与手动restart不变。
公网仍保留动态ECS、可信SSH、部署指纹、Access／OIDC和失败回收，不切换活动索引或扩大入口。
旧backup-intelligence-state仅允许可确认三库实际挂载的本机旧拓扑，运行远端database-tunnel时停服前拒绝；
要求既有归档镜像且不拉取，恢复基础容器仅取原运行交集。它不是当前混合拓扑的云端联合备份器。
云端业务／Checkpoint／认证事实须与本机原件／对象证据协调，逐库备份不能伪装全局一致快照。
详见[Phase 7交付](optimization/phase-7-report.md)与[运行恢复手册及取舍](optimization/phase-7-operations.md)。
本轮未解析／运行脚本、启停、设备推理、备份恢复、测试或部署；下一Phase 8待明确继续。

## Phase 6等待观测与索引读取（2026-12-07，未验证／未部署）

api/requestTiming独立于认证和API业务，只在浏览器User Timing中保留最近40个完成请求的分段measure。
apiRequest在原accessToken、fetch、JSON／Blob读取边界记录auth_wait／response_headers／response_body／total；
仅记录固定HTTP方法、白名单接口大类、状态及结果，无URL／query／ID／头／响应正文，不上传、不持久化。
不支持User Timing时降级；clearTaskCache清除自身measure，并通过代次拒绝旧账号在途请求的迟到计时。
这些计时不替代OIDC全流程、首屏、渲染、数据库或模型分段，也不能将响应头等待解释成纯网络或纯SQL耗时。
IndexGovernance首次带明确indexType／indexVersion时，任务恢复负责详情，版本列表不再重复详情查询或替换指定目标；
列表与详情代次分离，离页均失效；无明确资源时保留既有默认选择和手动重读行为。
Dashboard已有最多三路渐进读取、MemoryAdmissions已有列表／详情并行、原件已有ObjectURL与取消复用，直接保留。
数据库引擎pool_pre_ping／超时、PostgreSQL SKIP LOCKED、租约fencing及Checkpoint保护均不改。
普通准入分页仍逐项_get_example；get_many具有approved／有效性等检索过滤，不能直接替代治理查询。
没有SQL执行计划与实际等待证据，本轮不新增索引、批量治理Port或连接池／轮询调整。
详见[Phase 6交付](optimization/phase-6-report.md)与[观测说明](optimization/phase-6-observation-guide.md)。
未测试／构建／服务启动／性能实测／部署，下一Phase 7待明确继续。

## Phase 5记忆收益证据与口径（2026-12-07，未验证／未部署）

MemoryEvidenceSummary只消费既有effectiveness overview／run／scenarios；配对事实要求已完成且run_id一致。
窗口非空召回、评估字段组重读应用和正确字段净差分开展示，不相加为同一漏斗或独立发票数。
Verified Helpful／Harmful缺少逐项独立参考时保留未知，配对风险与服务端收益门禁另列，不新增判定状态或阈值。
MemoryEffectiveness读取使用代次隔离，并按scenarios返回的运行读取配对详情，避免迟到请求混用评估；
现有配对登记先确认费用和目标、阻止重复点击，网络／5xx后先查询后台任务，不自动创建新的任务。
EvaluationResults复用ExtractionMetricResponse／TrustedMemoryFieldMetricResponse已有计数显示分子分母。
field_accuracy当前评分预期非空字段；missing_recognition_accuracy比较缺失／非缺失分类；
memory_helpfulness_rate是前K命中预标注helpful，不等于生成正确改善，指标键与计算均未改。
现有MemoryBenefitBatch／EvaluationService保留frozen Gold、checksum、索引内容／版本绑定、同图排除及checkpoint复用。
现有配对vision／vision_ocr／vision_ocr_memory不冒充Schema／字段知识／案例知识A/B/C。
既有OfflineEvaluationService的文档／模板隔离及expected_memory_effects可复用；没有新增评估执行器、库或平台。
详见[Phase 5交付](optimization/phase-5-report.md)与[对照设计](optimization/phase-5-evaluation-design.md)。
本轮未读取真实业务数据、运行评分、模型／OCR、测试、构建、容器或部署；下一Phase 6待明确继续。

## Phase 4准入与发布减负（2026-12-07，未验证／未部署）

MemoryAdmissions在已有分页数据上按文档类型、Schema／目录、字段、审核类型、准入与来源状态分组。
显式选择同组候选后共用原因，ActionDialog固定原ID与revision清单；列表变化时禁止提交陈旧清单。
仍调用原governanceApi.decideAdmissions → MemoryGovernanceService.decide_admissions_batch：
原权限、单项revision、根／子幂等及独立审计不变，服务端硬失败仍不能由公共原因覆盖。
逐项显示批量结果；已知失败重读后仅保留本页可操作项选择，不自动重试。
网络／5xx或批次内未知失败在当前组件会话中阻止对应目标重复提交，显式读取原记录确认修订变化；
修订不变或读取失败保持未知，不解释为回滚。修订变化不证明本次操作成功，须核对决定／审计。
PublicationSummary只消费现有publication preview／status／overview与source_report，不新增读取或治理请求。
复用于合并预览与发布进度，展示范围、活动／目标版本、规则明细和上次引用；不推算修改项或全局冲突数，
旧引用不承诺可回退。GovernancePublicationProgress在目标、digest或阶段变化时关闭旧确认框。
ReviewedExampleGeneration、AdmissionAliasLearning、FieldAliasLearning、来源核验、派生投影与配对补偿均复用，
不改变fingerprint、event_id、Schema、API、数据库或Workflow；普通值修正不自动生成负向标签规则。
详见[Phase 4交付](optimization/phase-4-report.md)。未测试／构建／服务启动／部署，下一阶段Phase 5待明确继续。

## Phase 2工作台与导航（2026-12-07，未验证／未部署）

App.vue仅重组五组导航，保留16个页面键、懒加载组件、Hash解析与原权限过滤。
ExtractionWorkbench复用InvoiceFieldResults、既有原件预览、字段审核与确认快照：
异常字段优先，全部18字段可展开，金额三项联合对照不在浏览器推算；
集中空值确认只写用户明确选中项的现有confirm_correct草稿，不自动提交、不新增缺失分类。
按workspace容器正文宽度切换原件／字段／证据显示，保留同一组件中的草稿和位置引用。
原件高亮仍要求可信页号、尺寸与框映射，未支持的PDF页位置只显示引用。
读取与领取增加runGeneration隔离；原件预览沿用AbortController、ObjectURL复用与释放。
提交未知结果停用旧租约并保留草稿，通过原Run及Review读取确认；已提交但业务未完成时继续只读查询，
不根据客户端超时推断回滚，不自动重发，也不在提交后的轮询中自动领取下一轮审核。
数据流仍为Vue → invoiceApi → 原Application Service／Repository，API契约、Schema、Workflow与权限不变。
详见[Phase 2交付](optimization/phase-2-report.md)；本轮未测试／构建／启动／部署，下一阶段Phase 4待明确继续。

## Phase 3同次字段重排复用（2026-12-07，未验证／未部署）

用户当时明确先执行Phase 3，实施时Phase 2尚未开始。FieldSemanticBindingService.bind局部保存
_FieldRerankSnapshot，仅初次_rerank通过ID／有限分数校验且覆盖全部候选后可用；
传给_model_decision，在Provider对象、查询及完整有序目录定义一致时复用一次结果。
候选内容或顺序变化、部分返回、无快照均沿用原请求路径；快照不存Service状态，不跨请求／租户缓存。
_score_candidates及模型建议门禁继续执行，不缓存批准状态或来源资格，不改权重／阈值／预算。
精确别名快速返回和跨请求模型缓存暂缓，已有FieldLabelMatchingBudget、目录read_scope及批量重读保持。
本轮只完成代码与静态审计，无模型请求／工程测试／容器或部署；实际费用、性能和行为兼容待授权验证。
详见[Phase 3交付](optimization/phase-3-report.md)；Phase 2后续实施情况见本文最新记录。

## Phase 1审核诊断（2026-12-07，未验证／未部署）

extraction_validation仅调整field_presence消息及_user_action优先级，原分数、信号与路由保持。
review_presentation复用ReviewFieldResponse已有可选evidence_summary、primary_blocker、next_action，
生成review-diagnostics-v1只读展示摘要；不修改Workflow／保存请求／审核事实，不新建Schema字段。
当前null不证明缺失或不适用；旧可读性消息无法识别时退回未知。金额依赖不以共同勾稽信号互相循环等待，
也不把等待字段说成来源已核实。前端dataPresentation沿用原页面消费新原因标签。
domain/value_normalization新增identifier-hyphen-layout-hint-v1展示专用键，仅6个编号字段的ASCII连字符水平留白，
不改原comparable_value及NORMALIZATION_VERSION，不用于来源资格／自动放行／Gold评分。
legacy OCR去符号后取最大相似度的既有路径列为R9，需优先授权验证；本轮未更改判定，不宣称风险已修复。
详见[Phase 1交付](optimization/phase-1-report.md)，所有工程／业务验证待授权，当前到本阶段停止。

## 分阶段优化执行入口（2026-12-07）

统一计划保存在[optimization/implementation-plan.md](optimization/implementation-plan.md)，
阶段状态及固定续执行规则见[progress](optimization/progress.md)，首轮只读基线见[Phase 0报告](optimization/phase-0-report.md)。
P0事实基线已完成，P1以独立报告记录实施／暂缓及未验证范围；不将历史OCR实现或工作区未发布性能diff记成整个后续阶段已完成。
每次读计划、上一交付、Git及相关源码，仅推进下一满足条件阶段，完成后停止。
本计划禁止未经明确授权的测试／构建、模型调用、容器操作、迁移、提交推送及部署。

## Access邮箱会话（2026-12-07）

已将发票网页应用及其现有邮箱Allow策略session_duration由8h调整为24h，并通过云API读回。
保留应用AUD、域名、IdP及include／exclude／require／decision；未改变源站Service Auth或其他项目配置。
configure.py中首次创建网页应用与Allow策略的缺省同步为24h。旧Cookie不强制刷新或伪造续期，
24小时新会话依赖浏览器保存Cookie；Keycloak会话独立，不修改业务角色、租户或Token有效期。
恢复快照与读回结果仅保存在.data/invited-public私有目录；未启动容器或执行登录自动化测试。

## 公网读取与缓存优化（2026-12-06，工作区未发布）

Worker的Access验证、固定上游、请求白名单、认证Cookie传递和no-store回源保持。
仅成功200响应、无Set-Cookie／查询参数、带构建哈希且内容类型为静态资源的frontend路径，
返回private,max-age=3600供单浏览器复用；同时明确CDN-Cache-Control及Cloudflare-CDN-Cache-Control为no-store，
域名级原缓存bypass规则不改。HTML、OIDC、业务API、原件及未知类型响应保持private,no-store，
不使用公共缓存或此前可能影响Set-Cookie的cacheTtl覆盖。
缓存命中可避免再次下载非敏感脚本；这不缓存Access身份、业务响应或用户原件。

总览使用三路滚动读取，每项完成后更新自己的卡片；AbortController及当前请求归属限制迟到结果，
失败时保留原有卡片值并说明不是本次最新状态。准入页列表与已知ID详情同时读取，移除任务恢复中重复的详情读取。
准入原件预览只在当前详情中复用URL和进行中请求，详情重读／对象变化／卸载会释放并失效。
提取健康状态不再阻塞会话任务恢复；字段索引详情先展示，健康检查独立加载，
案例及字段健康请求使用独立序号防止旧请求覆盖新版本状态。写操作的确认和后端核验契约不变。

本次按用户约束仅修改源码和说明，不启动容器、执行测试／构建、访问云配置或部署。
没有实际耗时对比，不能声称性能指标已通过；前端与Worker仍需后续发布并更新部署指纹，启动预检不放宽。

## 阅读入口与最新运行记录（2026-12-06）

[README](../README.md)已整理为中文项目介绍、业务流程、来源优先级、部署命令与能力边界，
原2787行记录完整保存在[历史归档](history/README-before-2026-12-06.md)，旧日期描述不覆盖当前状态。
本页继续保存架构细节；README不再作为逐日变更日志。
后续已通过现有离线更新脚本显式选择compose.invited-public.yml，更新API及七个Worker，
部署时各应用容器健康，Run数205、模型调用数1454及提取队列状态保持。
此记录不代表新的图片提取、OCR设备推理验收、最终浏览器验证码链路或生产验收完成。

## 可选OCR与多源证据（2026-12-06）

依赖方向保持Router → Application Service → Port → Adapter；Workflow节点、路由和InvoiceExtraction不变。
VisionImage增加仅在预处理期间使用的可选PDF文本层，Processor通过已有PyMuPDF逐页读取，
有效字符不足30时不采用，单页最多200000字符。PdfTextLayerOCRProvider将其转成无分数、无坐标的辅助观察，
仅为当前视觉候选提供明确标签／值的等价支持，不生成业务值、视觉定位或字段冲突。
PaddleX Adapter及集中比较策略默认过滤score<0.5；过滤在OCR产物保存、字段绑定、文本复核前执行。
旧OCRValidationProvider的已评分观察同样过滤，未评分旧观察保留兼容，不伪称为已通过分数筛选。
视觉可读且唯一时无需OCR印证；OCR离线／空／低分／纯辅助绑定未决不单独产生审核阻断，
实际已接受来源异值、视觉字段歧义、金额勾稽与原件完整性仍按原门禁处理。
目录／案例准确性验收只展示OCR可用性；记忆效果评估保留视觉基线并复用，汇总不以OCR在线为必选条件，
两配对变体的OCR可用标记必须一致。PDF可用性单独记录，不当作OCR健康。

OCR运行时与业务镜像分离，CPU/GPU Compose共用服务位，restart=no，模型只读挂载，
无业务凭据、无宿主端口，仅加入internal的ocr-private网络；API、提取／拆分／评估Worker加入该网络。
启动脚本显式选择auto/gpu/cpu，只在启动阶段做一次GPU→CPU回退；普通项目启动不运行OCR。
依赖层通过本机已有运行时离线复用，配置镜像不下载Paddle/CUDA；不在本轮测试GPU／CPU推理。
未迁移数据库、未重算历史Run、未改写Gold／审核／活动发布。见[实现与边界](optional-ocr-sources-2026-12-06.md)。

## 公网登录Turnstile（2026-12-05）

用户确认保留Access邀请及Keycloak身份，采用独立发票widget、Worker侧验证、Keycloak原生表单的组合。
依赖方向：浏览器表单 → Access → Worker Siteverify门禁 → 固定Service Auth源站 → 回环代理 → Keycloak；
业务API仍由原OIDC验证及AuthorizationPolicy限制角色／租户，不把Turnstile当作认证身份。
turnstile.mjs限长读取64KiB认证表单，仅向固定Cloudflare Siteverify发送Token和可信边缘IP，10秒超时且无重试；
严格success／hostname／action／challenge_ts检查后剥离Token，保留原表单其余字段提交Keycloak。
认证HTML通过HTMLRewriter为POST authenticate表单注入同源脚本；脚本显式render，单次提交、过期重验、bfcache恢复；
脚本以Text模块发布，纳入六文件摘要。CSP保留原有约束，仅补必要来源，避免新增script-src破坏Keycloak原生内联脚本。
不新增表／迁移、业务API或Workflow节点；本地直接Keycloak开发流程保持，公网校验仅由受保护Worker执行。
Secret留Worker secret与被忽略私有目录，公开sitekey仅用于组件。源站仍要求Service Token＋回源键，无法经普通公网请求绕过校验。
同Zone免费managed规则只能挂载一次，保留原听书表达式以OR增加两个发票主机，所有原动作／override不改，保存恢复快照。
未开启Under Attack／Bot Fight／Turnstile pre-clearance。真实验证码及Keycloak浏览器链路待用户手动启动后完成，不宣称已验收。
详见[invoice-turnstile.md](invoice-turnstile.md)。

## 容器手动启动策略（2026-12-04）

本地invoice-intelligence全部容器与服务器invoice-intelligence-storage三个PostgreSQL服务统一使用restart: "no"。
基础Compose及本项目覆盖文件同步修改，现有容器通过docker update --restart=no原地更新，不重建、不停止服务、不操作数据卷。
共享网关及其gateway-restart.override.yml保持原常驻策略；此设置仅关闭Docker自动拉起，不取消用户显式启动脚本中的依赖启动。

## 受邀公网入口（2026-12-04，待最终浏览器确认）

新增独立运维／边缘目录scripts/public-access：根据前端API客户端生成136条方法路径白名单，
Worker与回环代理共享规则，未知API、Keycloak管理端、WebSocket及任意媒体目标拒绝。
Worker优先使用Cloudflare运行时ctx.access并严格核对应用AUD；未提供原生上下文时，
原生WebCrypto验证Access JWT的RS256签名、固定团队issuer、应用AUD、exp／nbf。
不以客户端邮箱头或Cookie存在作为放行依据；拒绝响应仅提供不含身份内容的诊断码。
前端回源清除业务Token／Cookie，业务API保留原Bearer，固定Realm只保留原生认证Cookie。
回源Service Token和两类私有键由Worker secret／本机受限私有文件提供，不进入前端、Entity或应用依赖。
所有响应禁止共享缓存；请求上限沿用26MiB入口，断源时失败，不回退旧公网源站。

Invoice-Cloud.ps1仅在本机运维侧发现当前Magpie Hub及真实工具；Resolve-InvoiceEcsConnection.ps1
核对项目绑定实例、地域、锁、状态及当前IPv4。显式StartIfStopped才允许启动，异常不返回旧IP。
Prepare-InvoiceSshIdentity.ps1从发票原可信公钥生成固定HostKeyAlias，不扫描新公钥或改写原密钥。
Start／Stop-InvitedPublicAccess.ps1已接入显式启停：实时ECS地址、项目中间件、SSH、后端、回环代理及Tunnel依序就绪。
Windows进程通过CommandLineToArgvW按完整参数匹配，--token-file及--metrics必须分别唯一且值精确一致；
启动失败按Compose service运行基线回收新启动服务，不因原运行服务的容器ID重建而误停。
这两项审查修复目前只有静态检查，未通过故障注入验证；默认停止只关闭发票Tunnel，不停止共享ECS或删除卷。
发票专属Access／源站Service Auth及Tunnel AUD保护已配置，Worker默认／预览URL禁用；只修改两条发票DNS及主机名限定规则。
Vercel现有53份构建产物与当前前端一致，防火墙要求专用回源键；旧源站路由已禁用并promote。
本人Access放行已见日志，更新Worker后实际网页及原业务读取仍需浏览器确认；ready保持false。
当前Keycloak26.4.7的KC_AUTH_SESSION_HASH已加入共享认证Cookie白名单，Worker与回环代理统一复用，
不将CF_Authorization传往业务身份服务。认证代理诊断仅记录路径、状态、Cookie名称及存在性，不记录查询参数或凭据。
已观察到cookie_not_found；漏传hash的兼容问题已修复，最终原因及新浏览器登录结果仍待边界日志确认。
补充确认：Worker上游原用cf.cacheTtl=0，对可缓存请求等同Cache Everything且会剥离Set-Cookie，
导致认证响应中的AUTH_SESSION_ID等Cookie无法送达浏览器；已改为cache:'no-store'。
Named Tunnel连接器在本机到边缘7844间歇超时后退出，远端回源返回530、Worker转503；
启动流程改为有界自恢复并额外校验真实回源health，不以本地metrics就绪作为完成依据。
当前无管理员账号开通入口；角色—权限映射、租户边界已存在，ADMIN_MANAGE尚未被任何路由使用。
受邀开通与最小权限方案见[账号开通与权限设计](account-provisioning-and-permissions-design.md)。
当前证据、启停及恢复说明见[受邀入口记录](invited-public-access.md)。

## 默认本地开发入口（2026-12-03）

默认`compose.local.yml`附加`compose.local-only.override.yml`，统一前端构建Authority、API Issuer及Keycloak Hostname为
`http://127.0.0.1:18080`对应Realm。管理脚本的PublicAccess改为显式开关；默认不包含公网网关和反向通道。
前端15173经Nginx同源`/api/`转发到原API，原件／预览仍由Application Service校验租户和短时下载授权。
不添加开放媒体代理，不修改数据库中的原件引用、审核事实或活动版本。三套服务器数据库继续经现有受限SSH隧道访问，
仅浏览器入口本地化，不迁移或清空本地旧数据库卷。旧域名、Vercel和公网配置只作为显式可选入口保留。
见[本地开发说明](local-only-development.md)。

## 双机运行入口

应用镜像维护：默认API、迁移及Worker共享`invoice-intelligence-api:latest`；
PowerShell构建入口在构建前将现有API容器实际镜像保存为`invoice-intelligence-api:rollback`，
无API容器时才回退读取latest，多版本API容器存在时拒绝猜测。默认不再生成Worker独立标签；
旧`-LocalBge`入口保留兼容服务标签。离线依赖底座独立保留，不因业务镜像清理而删除。
`scripts/cleanup-invoice-images.py`仅操作明确列出的历史仓库，保护所有容器引用、其他项目标签及digest；
BGE镜像清理需显式开关并确认运行应用未使用local Provider，不改模型文件、索引或业务事实。
维护过程不进入Router／Application／Domain数据流，不增加运行依赖；记录见[镜像维护](docker-image-maintenance.md)。
应用构建后的原清理入口允许回收无标签、无容器引用且仅绑定本项目应用digest的旧版本；
其他仓库digest仍受保护，当前／回退／依赖底座的具名镜像均不自动删除。

`compose.local-public.yml` 组合现有服务与 `compose.hybrid.override.yml`，默认移除本地数据库启动依赖，
通过 `database-tunnel` 的三个内网端口分别连接服务器业务、检查点、身份数据库。
服务器 `deploy/storage/compose.yml` 使用独立项目和数据卷，只发布服务器回环端口；
SSH 隧道严格核验主机身份、限制转发目标，前端／API／Keycloak 和计算 Worker 留在本机。
原件、派生文件、MinIO 及 Milvus 的本机存储边界不变。
数据库迁移采用备份、空目标检查、单事务恢复及逐表行数核对；不修改审核事实、Schema 或索引活动状态。
依赖方向仍为 View → API Client → Router → Application → Domain/Ports ← Adapter。
操作入口及停止命令见[双机 Docker 说明](hybrid-docker.md)。

## 本机容器与硅基流动

`compose.desktop.yml`／`compose.desktop-public.yml` 将既有服务组合为可直接运行的本机入口，
API、迁移及 Worker 共享安装了当前源码的应用镜像；OCR 经宿主机地址访问。
文件适配器固定为 `local`，原件及派生文件由本机 `invoice_documents` 命名卷持久化，
API、各 Worker 和生命周期处理共用 `/var/lib/invoice-intelligence/documents`；
PostgreSQL 保存引用及业务事实，不保存原件文件。下载仍经 API 校验租户与权限。
本机 MinIO 保留给 Milvus／Gold 等功能；混合入口不发布宿主机端口。
数据库已迁至服务器，原件、派生文件及 MinIO 数据仍留本机。
`SiliconFlowProvider` 实现既有 DenseEmbedding、Reranking 和 FieldSemanticReranking Ports，
由 `bootstrap.py` 组装，并登记真实模型版本和允许的能力。仅发送已脱敏文本，
不改变 Domain、InvoiceExtraction、Workflow 或租户信任边界。
默认移除 BGE 的启动依赖；原 BGE 文件及显式本地模式保留。评估和投影 Worker 按需运行。
受控重建入口通过既有 PostgreSQL 来源／治理服务生成非活动派生索引，禁止自动激活；
旧活动索引和审核事实保持独立。新模型启用前必须完成对应版本核验与发布。
部署边界和当前入口见[双机 Docker 说明](hybrid-docker.md)。

## Vercel 与本机服务接入

浏览器通过 `https://invoice.takagihub.online` 访问静态前端及同源 API／OIDC 路径。
Vercel 项目路由将 `/api/`、`/realms/invoice-acceptance/`、`/resources/` 转发至固定 HTTPS 源站
`origin-invoice.takagihub.online`。服务器共享 Caddy 按域名匹配，仅将项目路径代理至
`127.0.0.1:18082`；本机 `public-tunnel` 经 SSH 反向转发到 `vercel-gateway:8080`，
网关分别代理 API 与 Keycloak，其余路径返回404，不公开身份管理入口。
公网反向通道使用独立受限密钥，严格核验服务器公钥，不暴露服务器转发端口。
数据库 `database-tunnel` 与公网 `public-tunnel` 独立，重连不改变固定源站和 Vercel 规则。
`compose.vercel.yml` 固定公网 Issuer，API 在 Docker 私网读取 JWKS 并保留签名、受众、租户和角色校验。
公网入口不改变 View → API Client → Router → Application → Domain/Ports ← Adapter 的依赖方向。
`scripts/manage-intelligence.ps1 -Action start -PublicAccess` 复用既有离线依赖并启动受限网关和隧道。
公网 Issuer、Keycloak hostname、网关可信转发头及前端 OIDC Authority 统一使用当前域名，
客户端回调允许该来源并保留 PKCE S256。Vercel 项目路由经 stage／promote 生效，
前端构建变量变更通过 Git 源重新构建发布；不修改数据库结构、原件位置或索引活动状态。
部署、运行条件与验证边界见[公网接入说明](vercel-local-backend.md)。

登录展示使用 `deploy/keycloak/themes/invoice-intelligence/login` 中的 Keycloak 继承主题，
由 Compose 只读挂载到身份服务。CSS、品牌页脚及文案扩展 `keycloak.v2`；账号表单、密码显隐、
错误校验、会话检查和授权跳转仍由 Keycloak 26.4.7 提供。Realm 选择主题及默认简体中文，
前端继续执行原有 OIDC Code + PKCE 流程；登录展示不依赖 Vue 构建或业务 API。
部署入口和验证范围见[登录主题说明](oidc-login-theme.md)。

工作区布局精修仅调整 `Dashboard.vue` 模板及既有 `console.css`、`workbench.css`、
`governance-design.css`。总览保留原有请求、未知状态、风险排序与任务跳转；导航、表格和面板样式
沿用既有双主题变量。Figma 通过现有令牌与组件实例组织深色、浅色及移动端稿；Stitch 保存
经合成数据渲染并回读一致的HTML／PNG。Vercel 从本机前端源码构建正式版本，API与OIDC转发仍走现有网关。
View → API Client → Router → Application → Domain/Ports ← Adapter 的依赖方向不变，
无后端、数据库、Schema或Workflow变更。入口、证据和边界见[布局精修记录](workspace-layout-polish.md)。

`InvoiceBatchWorkbench.vue` 通过局部 `::file-selector-button` 样式统一多文件选择入口，
复用现有主题变量与原生文件控件，未修改文件筛选、多选、拖放、上传请求或依赖方向。
构建及6个隔离浏览器场景通过，未调用真实上传API。

2026-12-01 设计同步补齐仅调整前端展示：`governance-design.css` 对齐15页面板与资源状态；
`FieldSemantics.vue` 将既有正式绑定信息分为三卡；`FrozenGoldBrowser.vue` 复用 `ResourceState` 展示加载、空白、失败和重读，
保留原查询与迟到响应围栏，未增加写请求。依赖方向与API／Schema保持不变。
构建、247项单元测试、224个全站场景及17个隔离专项场景通过，未启动服务或部署。
详见[同步记录](governance-figma-implementation-2026-12-01.md)。

2026-12-01 新增15页独立Figma布局稿及前端展示调整。入口 `frontend/src/main.js` 加载
`governance-design.css`，通过已有 `data-workspace-page` 限定路由；四个Vue模板调整展示分区和DOM顺序。
不变更API、业务判断、身份、Schema与数据库，依赖仍为View → API Client → Router → Application → Domain/Ports ← Adapter。
247项前端单元测试、224个隔离浏览器场景通过；未启动服务或部署。
详见[15页设计实现记录](governance-figma-implementation-2026-12-01.md)。

2026-12-01 Figma → Vue 实现补齐：新增纯展示组件 `ExtractionDocumentBar.vue`，只接收文件／预览与
请求状态并发出选择、拖放、移除和启动事件；`ExtractionWorkbench.vue` 继续持有状态及调用原 API。
查询、恢复和原件字段标注保留在可展开详情中；预览／审核布局与输入排版使用现有主题变量。
没有增加 API、业务 Schema 或权限判断。构建、247项前端单元测试及48个隔离浏览器场景通过，
未启动服务或部署；边界见[实现记录](workbench-figma-implementation-2026-12-01.md)。

2026-12-01 提取页 Figma 优化稿已落地到 Vue：审核区与原件并排，待审完整字段读取现有
`current_invoice`，完成态读取原结果；字段定位复用唯一当前证据与原图尺寸映射，不增加请求。
仅调整 View、共享字段展示组件的可选定位能力和提取页样式；View → API Client → Router →
Application → Domain/Ports ← Adapter 的依赖方向、Schema、可信身份和审核租约契约不变。
构建与247项前端测试通过，未启动服务或部署；浏览器验证及字体差异见[实现记录](workbench-figma-implementation-2026-12-01.md)。

2026-11-28 最终稳定验收完成：后端2984、前端247、双构建、浏览器回归及28组共享中间件必需分支通过。
全库源码／测试Ruff为零，八个应用容器404源码一致，原业务及活动版本不变。
全局门禁仅表示约定工程与合成贯通范围通过，不代表业务准确率或生产验收。
最终证据及后续边界见[修复验收记录](final-remediation-2026-11-27.md)。

2026-11-27 追加事务围栏：Extraction Worker通过Application Port绑定可信租约ContextVar，
SQLAlchemyBusinessRepository在七个原事务写入口读取当前租约并SELECT FOR UPDATE，校验租户／Run／文档作用域、
token和有效期。业务事务与领取事务通过同一work item行锁线性化，禁止旧Worker接管后先写事实再被finish拒绝。
不修改InvoiceExtraction、数据库结构和LangGraph路由。API同步调用保持原有无Worker租约路径。
共享验收工具复用现有PG／Milvus／MinIO／OIDC，仅使用独立测试库／Bucket／Collection／Realm；
不会对原库执行迁移或恢复。Checkpointer通过组合根统一装配FencedCheckpointSaver，
在aput／aput_writes期间持有同一业务队列行锁；租约失效直接抛出ExtractionLeaseLostError，
不生成可污染后继恢复的failed checkpoint。运行404文件已与八个应用容器逐项一致，
详见[修复记录](final-remediation-2026-11-27.md)。

2026-11-28 补偿重试沿用现有CatalogPublicationService → PairedIndexPublicationService →
索引Application Service → Repository／Milvus Adapter的依赖方向。首次切换保留历史checksum键；
显式重试把服务端activation_stage传入内部切换与回退，使用独立幂等凭证，保留此前完成及回退记录。
目标索引曾激活时，使用既有已发布目录恢复模式；否则保持首次发布门禁。签发、来源、当前活动组合、
排空及单写入者检查均保留；不增加公开API字段、数据库表或Workflow路由。

2026-11-27 用户要求减少重复搭建，验收已切换为复用现有开发栈。新增有限入口
`scripts/run-existing-acceptance.py`：先读取停止标志、业务摘要和容器镜像，调用现有 PKCE 浏览器脚本，
完成后三者重新比较。该入口不构建镜像、不停止容器、不执行治理或提取；仅扩展本地验收工具，不增加业务 API。
`scripts/acceptance-live-browser.py --matrix` 在独立浏览器会话运行管理员16页×双主题×7尺寸，
并保留 Reviewer／Governor 的200／403和ready检查。业务请求只允许GET／HEAD／OPTIONS，页面5xx与脚本异常独立阻断。
运行后端仍是原镜像，工作区修复尚未部署；只读浏览器通过不能代表新后端已上线或全部写入分支贯通。
见[复用开发栈验收记录](existing-stack-acceptance-2026-11-27.md)。

2026-11-27 全局分支验收新增独立环境工具，不借用开发配置／密钥／卷，应用连接内部网络，固定目标Gateway提供本机入口。
真实PG外键发现的财务／交易父子写入现于原事务内有序flush；训练Run、导出、Job及审计由现有Registry同事务登记，
复用不可变导出元数据；内部Port增量支持传入TrainingRun，不增加公开字段、表或迁移。
Harness原固定流程增加已有尝试预算检查与协作取消，不改变Invoice LangGraph节点或路由。
修复仅在工作区和隔离镜像；完整验收仍进行中，见[实施记录](branch-acceptance-execution-2026-11-27.md)。

2026-11-27 新增独立治理发布凭证；日常字段发布不要求Gold或准确性验收Run。
Router仍只调用Application Service，bootstrap统一组装ReleaseVerificationService供运行、激活、回滚和状态查询使用；
严格准确性服务继续独立验证Gold凭证。field_only显式关闭案例检索，paired保持批准来源及当前证据要求；
发布凭证复用现有Artifact、幂等、受控证据留存及审计，无新表／迁移。旧快照仍按accuracy＋paired读取。
评分分项为既有值的可见性扩展，不调整权重、阈值或Workflow。
本轮后端2901、前端247、双构建及浏览器回归通过；八服务已离线更新、各401源码匹配、healthy、ready200，
旧活动发布完整核验通过，业务pins／Run200／提取队列／停止标志保持。回归门禁通过，规范积欠853项独立记录。
新治理发布只在隔离环境验证，未真实激活；准确性及生产验收未执行。
实际验证证据见[治理发布说明](governance-release-2026-11-27.md)，下文旧记录保留历史含义。

2026-11-27 后端新代码通过现有离线脚本部署到API和七个现有Worker，八服务同镜像healthy，
各399个Python源码摘要与工作区一致，NULL规范化在容器内合成验证通过。
模型／Prompt／目录／索引／发布绑定未变，未迁移数据库或新增提取。
字段关联测试模块仅整理格式，AST保持一致，规范积欠降至1016；后续业务效果和生产验收独立推进。
真实审批对象核对及证据见[部署记录](backend-redeploy-2026-11-27.md)。

2026-11-27 最新执行范围收敛到已有五张试跑，执行器在读取服务或提交前检查停止标志，
其余 48 张不再提取。验收采用严格／业务内容双口径，仅对备注、凭证号的连字符排版空格兼容；
DN/CN 已由用户明确裁定为空值，并确认视觉 NULL 与业务 null 语义一致。
Domain 共享精确标记规则，由结构化响应 Adapter 和现有校验节点规范新值，原文候选仍保留；
直接校验路径和验收业务评分复用该语义，不改写历史 Run／人工事实／Gold，也不自动批准缺失字段。
代码已隔离回归并更新运行容器，详见[空值语义处理](null-semantics-2026-11-27.md)。
临时宽泛空值门禁及绕过内容阻断的命令已撤掉，
原校验语义已恢复。五张中的运行版本差异、源码与隔离／真实验证边界见[收尾记录](five-sample-acceptance-2026-11-27.md)。
最终稳定源码轮次 `20261127-114206-727355`：后端2846、前端246、双构建及浏览器通过，
回归门禁通过；1034项规范积欠仍在。五张结果不等于同版本准确率或生产验收通过。

2026-11-27 增加有限批次图片验收工具：现有上传／提取 API 与认证只读探针配合，
按 checksum、可信租户和来源快照复用参考；旧 Gold 不改写，AI 与正式人工评分分离。
执行器采用单实例锁和提交前持久化意图，未知 POST 结果不重发，已知 Run 只读恢复；
`audit` 保留严格评分及业务阻断。Gold 默认独立标注不读取本轮模型建议。
本轮未改变 Entity、业务公开 API、Workflow、数据库或活动索引。
备注和凭证号保留原始字符串严格评分，并另设仅半角连字符两侧普通空格的业务内容口径；
新鲜只读审计、相同 Run 和零业务误放才可继续，详见[图片验收记录](invoice-acceptance-2026-11-27.md)。
参考文件使用显式 checksum 白名单；自动评分拒绝人工修正后的 checkpoint 和持久化审核事实，
Gold 原件详情按 generation 校验后才写入视图。最终后端 2836、前端 246 及浏览器回归通过，
全库规范仍有 1034 项。新增队列等待循环仅重核提前唤醒后的剩余间隔，不改变等待预算或请求次数；
该补丁尚未更新到本轮固定镜像，真实只读验证与源码回归分别报告。

测试基线修复：Harness 执行编号提取为 Domain 共享纯函数，Workflow 与 Worker 复用历史编码，
不改变节点、路由或事实类型。验收执行器新增 F 类及限定 E/I 门禁，报告区分回归通过、全库规范清零和业务验收；
原严格 passed 与退出码保留。原 9 项失败已解决，2804 后端、242 前端及两角色真实只读检查通过，
其余规范问题为 1034 项。开发 API／已有 Worker 已按授权离线更新，业务 API、Schema 和数据库未改变。
实现、依赖方向及验证边界见[基线修复验收](baseline-repair-acceptance.md)。

2026-11-26 持续验收执行器按任务调用现有 pytest、Node、Vite 和 Playwright，并按轮次保留结果。
隔离构建仅在子进程中关闭 OIDC；真实检查使用独立测试账号会话，业务请求限于读取，
不保存业务正文或认证信息。监听模式只触发验收，不自动部署、治理、调用模型或改变业务状态。
本轮已按用户授权离线构建并启动当前 API／已有 Worker，前端使用原 acceptance 配置；
业务 API、Entity、Workflow 和数据库无变更。首次全量回归有 9 项失败，不能宣称全量通过。
入口、数据流、故障分类及人工门禁见[持续验收记录](continuous-acceptance-2026-11-26.md)。

2026-11-26 当前状态与验收证据从[项目状态入口](project-status.md)及
[当前版本验收清单](current-version-acceptance-2026-11-26.md)读取。
清单分别记录源码实现、隔离验证、真实开发环境执行及生产待验收边界；下文按日期保留架构与执行历史，
不把旧 Schema、小规模演练、ready 或注册状态直接当作当前版本生产通过。
本次仅整理文档；依赖方向仍为 View → API Client → Router → Application → Domain/Ports ← Adapter，
业务事实以 PostgreSQL 为源、Milvus 为派生索引，API、Entity、Workflow、迁移和运行配置均无变更。

2026-11-26 晋升与交易候选查询：新增 GET `/api/v1/model-promotion/{candidate_id}` 和
GET `/api/v1/transactions/candidates/{candidate_id}`，Router 仅调用原 Application Service。
查询携带 `TrustedTenantContext.tenant_id`，复用现有 PostgreSQL tenant+candidate 查询并隐藏跨租户存在性；
没有查询时写入、模型调用、重复分析、审计副作用或 ORM 直连。
鉴权复用已有 `model:promote` 与 `transaction:review` 权限，响应复用既有 candidate／assessment schema。
前端回读最新 revision；404／403 清除旧详情并保留目标编号供显式重试。
详见[候选查询实现](candidate-query-2026-11-26.md)。

2026-11-26 前端导航与任务层：App 采用五组侧栏和按需页面，workspace 定义六类任务及 Hash 白名单。
useTaskPage 将各页已读取资源状态报告给任务壳；步骤及专业视图切换只改变展示、定位及获准资源引用，
不新增后台 Workflow。URL 不持久化业务值、租约、认证 token 或幂等键；未提交草稿留在会话内存。
跨页引用恢复调用只读 Client；晋升／交易候选现已补齐独立 GET，刷新后读取保存的详情和最新 revision，
不通过 POST 重建。身份失效清理缓存，tenant、actor、revision 与审核校验仍由原 API 保证。
依赖方向保持 View → Client → Router → Application → Ports；无后端 Schema、数据库或认证协议变更。
测试与截图均使用隔离数据，见[实现及验收记录](frontend-workspace-experience-2026-11-26.md)。

2026-11-26 登录介绍组件 LoginLanding 只接收 loading、error、theme，发出 sign-in／toggle-theme
展示事件，由 App 复用原 beginSignIn、restoreSession 与主题切换。认证仍沿 App → auth/session.js →
oidc-client-ts → 已配置身份服务；不在前端收集密码，不新增认证接口或改变权限判断。
登录页的流程说明为固定介绍，不表示后台任务进度。见[登录入口说明](frontend-login-2026-11-26.md)。

2026-11-26 提取页视觉试点：App 仅在 `#extraction` 设置 `extraction-pilot` 样式作用域，
由提取视图按需加载对应 CSS，其他路由继续使用现有主题。上传、幂等恢复、结果查询与审核仍沿
View → API Client → Router → Application → Ports；不新增业务状态、Entity 字段或 Workflow 节点。
隔离视觉构建只用于截图，不改变正常 OIDC 配置。详见[试点与验证边界](frontend-extraction-pilot-2026-11-26.md)。

2026-11-26 正式组合证据保留：AccuracyPublicationService签发后沿原require_record链路收集
DocumentArtifactService实际读取的依赖，校验全部内容与checksum，经StoredObjectRepository
单事务以tenant/object/revision/不可变元数据CAS延长生命周期。保留期使用datetime.max作为
正式证据长期保留标记；不改变不可变正文或原验收资格。旧状态、原到期时间、revision、
checksum、actor与原因保存在独立publication-retention技术审计，普通派生对象仍按原策略清理。
无新数据库、Entity字段、Workflow节点或Router直接持久化依赖。

既有证据恢复仅通过明确运维入口scripts/retain-publication-evidence.py（默认只读核验，
--commit才写），只允许当前同租户active正式引用。ContextVar限定的恢复视图允许读取
available/delete_pending且未显式要求删除的派生证据，以既有完整签发校验验证依赖图；
全部文件重新核验checksum后才事务恢复。deleted、deleting、显式delete_after、租约、
元数据漂移、内容丢失或来源资格失效均拒绝。正常请求不启用恢复视图，不绕过过期检查。
每次上限4096对象/256MiB，持久化前再核对正式引用；恢复不创建验收或发起模型请求。

本次当前正式引用59922596…，字段验收5d4a8752…在11月19/20日到期，变为delete_pending，
但文件仍完整。暂停清理后严格恢复309份依赖，追加一份审计，普通snapshot再次核验通过；
清理Worker已更新并恢复。提取入口publication.acceptance_unavailable现在保留Trace日志，
前端显示需管理员恢复证据，且不为该类错误自动轮换Idempotency-Key再次提交。
最新文档ae570976…已收到202，Run run_628267323e03489cba6a977096a50202；
实际终态须查询Run，入队成功不代表自动准确性全部通过。
本次未运行自动测试；完成语法编译、前端构建、依赖校验、恢复数据核验及真实任务入队。
保留期恢复不自动删除旧证据；明确删除/租户清理仍须走既有授权生命周期操作。
首次恢复后Run已进入pending_review，发现Text review data的递归安全检查拒绝合法空字符串，
导致文本请求发出前被QwenPayloadPolicyError阻断。Provider现在仅对非空字符串执行原禁传校验，
不删除或补写业务值，Schema及载荷大小检查仍保留，含Base64/data URL的非空字符串仍拒绝。
同图以独立幂等请求创建run_4118a74d6edd477a8ba1d9702c551902，保留前Run及审核事实。
最终确认：该Run的视觉与文本模型调用均成功，文本耗时21475ms，响应引用
resp_0755d24c6e25a464016b07f87a547887d2bdb76eeda0012fdb。验证结束为pending_review，
18字段已生成，company_name、invoice_collection_type_desc、invoice_unique_code、is_seal、
po_number、voucher_number待人工审核；未代替审核人确认。Trace d1846dbde00642b993b484844a641057。
认证ready=200、8应用容器healthy、前端15173模块读取200且包含新版提示。最终部署使用既有
依赖镜像离线构建，无CUDA或Python依赖下载；原签发checksum与309份保留证据不变。

2026-11-26 双主题视觉修正：共享CSS采用石墨灰／雾灰和蓝色强调，提供低优先级按钮基线，
修正网格相邻边距和空状态留白；提取页仅折叠次要查询、合并重复展示，不改变查询或写入事件。
焦点层在下一帧核对可见性，避免浏览器默认滚动竞争。业务依赖与权限边界不变，
未启动服务或部署。见[色调、布局与验证](frontend-tone-layout-2026-11-26.md)。

2026-11-26 UI/UX全站增量：共享模态焦点层只管理DOM焦点、背景inert及滚动，不处理业务授权；
App按实际固定栏尺寸留白，并按需显现被遮挡的已聚焦控件。审核多错误摘要仍定位原字段控件，
不变更审核请求或幂等/revision契约；View→Client→Router→Application→Ports方向保持不变。
设计系统、验证及设备验收边界见[本轮记录](frontend-ui-ux-2026-11-26.md)。

2026-11-26 前端全站重构在工作区完成：App Shell 使用固定页面白名单和按需加载，支持主题切换、
功能检索和流程入口；固定流程说明不表示后台进度。治理确认快照只采用已读取目标与revision，
显式确认后通过原Client提交；409停止使用陈旧目标。图片读取归入统一请求计数和超时，分页失败
保留原游标，案例详情及投影隔离迟到响应。依赖仍为View→Client→Router→Application→Ports，
新建Gold表单固定当前5.0.0，既有记录仍按原版本读取并保留显式修订，不自动迁移。
未改Entity、Workflow、数据库或权限契约，未启动服务。见[实现与验证边界](frontend-refactor-2026-11-26.md)。

2026-11-26 Magpie路由组1接入复用现有Settings→bootstrap→QwenRemoteClient Responses分支，
新增可选local_model_api_key（SecretStr、repr隐藏），仅本地协议优先使用；无配置时仍回退
LOCAL_CODEX_API_KEY。本地.env的视觉、字段复核、查询改写、记忆质量模型均为auto/gpt-6.1-sol，
reasoning=low、store=false。宿主机127.0.0.1:3425/v1，Docker host.docker.internal:3425/v1。
Schema、Domain、Workflow、历史Run及验收绑定不变；路由组名不证明底层模型版本固定。
修改前两次授权文本连接请求成功，含现有Provider结构化契约；图片及容器连通尚未验证。
本次未运行自动测试，未启动服务或部署；新模型标识不自动继承旧候选验收资格。

2026-10-21 单张审核证据与布局修复（工作区完成、未部署）：Workflow的_review_request为
待审字段保留accepted且association_verified的OCR绑定，展示资格不等于业务值自动通过。
Application先排除明确序号/行号标签，Domain只新增对应ignored原因白名单，仍禁止选择字段
或携带候选；InvoiceExtraction的18字段、Workflow节点和路由不变。
前端选择标签和值框后显式填入人工修正草稿，复用原selected_ocr_reference/association_index
契约；提交经既有Router→ReviewTaskService→CorrectionApplier→BindingService，核对值框
同源、审核值一致、租约和revision，不绕过人工确认，也不自动批准别名或准入记忆。
验证和服务不可用边界见[补充记录](label-layout-review-2026-10-18.md)。

2026-10-21 21805e45…通过activate_attempt_2完成配对切换，正式组合59922596…，
completed且consistent，运行入口已恢复、ready=200。旧activate回退事实只读保留，
复用已签发组合、无新增模型发送。详见[最终核对](publication-resubmit-timeout-2026-10-21.md)。

2026-10-21 回退后的显式activate复用既有签发引用，通过Application追加activate_attempt_N。
_result/status/recover读取最新激活阶段，成功及补偿证明按尝试隔离；旧回退证明不能结束新在途请求。
再次切换仍核验原正式组合、完整来源、权限与运行时暂停排空。前端rolled_back显示重新切换入口，
不发起模型验收。Entity、Port、Schema及Workflow不变，验证与执行记录见[发布恢复](publication-resubmit-timeout-2026-10-21.md)。

2026-10-21 发布恢复继续沿用Router→Application→Repository/Provider边界。
严格识别同执行视觉成功、文本暂时失败且无结果/审核/租约的Run，独立重提入口不修改旧事实。
前端重提/激活请求不创建等待计时器；配对首次激活使用正常发布模式，补偿及显式回退才使用
restore_published_catalog。当前验收已签发，激活恢复结果见[执行记录](publication-resubmit-timeout-2026-10-21.md)。

2026-10-20 20:23按用户要求先核对连通：认证业务API就绪200，独立单次文本推理经现有
QwenRemoteClient与openai_chat协议调用gpt-6.1-sol，47秒后上游502过载。推理未通过，
未启动组合验收恢复，不新增业务Run或发布预算，不修改Provider、Domain及Workflow。

2026-10-20 `MemoryGovernanceService._require_published_pair_target`读取旧正式验收时
显式传入既有`allow_released_model_migration=True`；只兼容读取旧正式记录，不改变候选
验收与目标配对门禁。不同字段/案例目标仍拒绝单独切换，前端明确指向发布进度。
依赖及信任边界不变；验证与执行边界见[单索引激活诊断](semantic-activation-guard-2026-10-20.md)。

2026-10-20 `CatalogPublicationService.issue/attach_acceptance`完成原有签发及配对写入后
返回`read_status`，写前完整资格核验不变。前端签发独立等待300秒，超时仅查询同发布的
对应签发阶段和必要配对关联，不重发写入；高级手工关联与发布内验收互斥。
前端 → Router → Application → 原Port的依赖方向不变，保存展示不作为授权。
事实、验证及剩余边界见[签发超时修复](publication-issue-timeout-2026-10-20.md)。

2026-10-20 `text_review_batch.prepare_review_batches` 在全证据汇总超限时按完整观察分包，
去除顶层已有的重复副本；每批保留18字段摘要和共同容纳的完整竞争组。
`FieldPatternMatchingService.apply` 通过原Port逐批调用Provider并保存独立审计，
合并仅保留一致且引用有效的建议，再执行原完整证据及来源门禁。正常载荷仍单次请求；
不改Entity或Graph，依赖方向不变。验证与边界见[修复记录](summary-review-batching-2026-10-20.md)。

2026-10-20 CatalogAccuracyValidationService.read_status 对已持久化的 unavailable/error/circuit_open 类别调用既有 failed_transient_execution 证明，访问拒绝仍调用 failed_access_execution；MemoryAccuracyValidationService 继承同一路径。只有有效未激活索引及可信租户的终态无租约失败才返回 fresh_submission_allowed=true，错误文案本身不授予资格。前端沿用该标记显示独立重提，后续 new_attempt_preview/start 的事实核验不变。此次修复不创建Run、不复用旧费用确认、不改变Schema、Workflow或依赖方向。

2026-10-20 发布快照的三个完整来源核验写入口在前端使用独立180秒等待：preview、preview-latest、create。Trace 8a3ca1b3b2a343b6be9d2b4146546a0b 的来源扫描约47.6秒、总耗时62.1秒且成功，原通用5秒预算导致前端提前取消等待。Router → Application → 原来源核验链路不改，不跳过资格检查、不引入重试。通用请求和目录轻量读取预算不变；新模型迁移通过新固定发布完成，不改写旧发布校验摘要、签发或Gold。

创建 Trace 8e209e4ff21647708eef50ee90e9a698 已保存快照，但返回 status 会再次执行 \_verify/preview 与 overview 的两轮来源扫描，最终182.1秒成功。create 在完整预览核验并持久化后改为 read_status 返回保存元数据，相同幂等请求亦读取已存结果；后续 prepare、validation、cost、issue、activate 的写前核验保持不变。只读响应明确 source_eligibility_rechecked=false，不作为执行授权。

当前模型独立发布身份及执行事实见[重新验收记录](sol61-publication-requalification-2026-10-20.md)。费用弹窗同步移除已取消的固定三次单逻辑请求上限说明，仍显示首次验收／普通恢复累计授权及人工独立验收边界。

2026-10-20 共享 QwenRemoteClient、视觉及文本 Provider 默认使用无逻辑累计上限的发送计数器，ModelCallRecorder 通过原 Port 向 Repository 传递 limit=None；PostgreSQL 仍按原锁顺序原子登记历史累计并核验发布授权，显式正整数预算仍可用。传输重试不再裁剪到两次，而是遵循 Settings.max_retries，格式修复仍有限，SDK 内部重试保持关闭。失败恢复证明接受同执行且连续的任意正数暂时失败记录，其余租户、终态、租约和无结果／审核条件不变。未改变 Domain、Entity、Workflow 或依赖方向，不清零历史计数、不自动启动失败 Run；本条取代下文历史固定三次逻辑请求上限描述。

2026-10-20 本地 `.env` 四类模型配置统一为 `gpt-6.1-sol`，由既有 Settings → bootstrap → Provider 注入；协议仍为 `openai_chat`，推理档仍为 `medium`，不改变 Port、Domain、Schema 或 Workflow。网关只读模型目录已确认目标存在，尚不构成真实推理或正式验收证据。历史运行与固定发布快照保持原模型版本，模型迁移不授予旧验收资格；新候选须独立固定快照并重新验收，不扩展模型别名等价策略。

2026-10-20 ExtractionQueueRepository 新增 failed_access_execution 只读证明，SQLAlchemy 实现核对租户、终态、唯一视觉 access_error、保存 access_denied 错误码、无租约及无业务结果或审核。Application 仅在显式 fresh_execution 的前序校验中使用；默认恢复和 Provider 重试仍拒绝认证失败。发布绑定、启动二次校验、累计发送预算和最终签发策略保持原规则。

本次已部署并独立提交，视觉再次HTTP403，未执行文本、案例签发或切换；累计15/24。旧正式组合仍consistent且runtime_available=true。恢复入口不代表上游授权已经恢复，实际终态见[执行记录](visual-date-type-repair-2026-10-20.md)。

2026-10-20 日期修复与fresh_execution待审重验已部署到8个同镜像应用服务。待审前序须有完整固定绑定的自动验收阶段且不含人工更正，最终仍待审；启动再次验证，预算事务要求最新前序及全部后台任务结束且无租约。新Run完全重取视觉和文本，旧审核只读，签发门禁不变。真实视觉请求遭上游403/auth_failed后停止，累计14/24；旧正式组合仍consistent且runtime_available=true，未激活新目录。见[执行记录](visual-date-type-repair-2026-10-20.md)。

2026-10-20 VisionExtractionService的日期类型解析触发条件修复：共享绑定服务未识别的类型描述，以及已知日期／时间描述，均先通过当前目录唯一明确标签、同页唯一可读视觉候选和既有日期解析器确认存储类型。已知非日期类型不被覆盖；不从描述词推断日期，不生成值、值框或来源资格。数据流仍为Application规范化→既有绑定Port及评分→OCR比较→确定性Validator，Domain、Workflow、Prompt及Schema不变。338项定向测试通过；只读保存证据回放18字段通过不等于新的正式签发。部署后结果见[修复记录](visual-date-type-repair-2026-10-20.md)。

2026-10-20 API恢复后的fresh_execution实际以新Run独立执行视觉及文本，各一次成功；供应商编号基线一致且无需审核，日期两字段因来源关联未唯一确定仍待审。Application保存review_required，未调用案例签发或配对切换；旧正式引用consistent、runtime_available=true。预算累计13/24，未用人工结果替代自动资格，未修改业务代码或依赖方向。见[执行记录](text-review-recovery-2026-10-20.md)。

2026-10-20 独立重验沿用cost-confirmation可选fresh_execution及resubmission_id；Router只转交Application。Application确认同租户前序completed且签发评估明确为automatic target missing，或既有Repository已证明视觉暂时失败，清除新快照中的视觉恢复及修复继承引用，以新Run执行视觉和文本；原审核、Gold及失败事实保留。启动再次检查资格，预算事务锁定发布最新前序并检查全部启动/审核恢复任务已结束且无租约；累计发送额度和幂等不变。默认文本恢复路径不变，合格前序必须签发、不能重验。191项相关测试通过；真实新Run因11341未监听连接失败，尚未激活，见[执行记录](text-review-recovery-2026-10-20.md)。

2026-10-20 当前样本按用户授权通过ReviewTaskService的claim/submit、队列恢复及既有CorrectionApplier完成单字段人工更正。最终18字段均有已核验OCR绑定，供应商编号保留human_correction，其余17项visual不变；完整检查点确认原OCR绑定已accepted，实际缺口为视觉missing。人工更正后的completed不能替代AccuracyPublicationService要求的目标自动通过资格。本轮未改业务代码、门禁、Gold或正式组合，未新增模型发送；见[执行记录](text-review-recovery-2026-10-20.md)。

2026-10-20 最终切换操作实测停在案例签发：HTTP409，Run仍pending_review，attribute_1当前为空且模型复核insufficient。正式验收要求Run完成、目标自动通过，并排除HumanCorrection对目标资格的贡献；人工确认不能替代缺失的自动来源证据。不执行未签发组合的配对切换，旧正式引用元数据consistent。无业务逻辑或门禁修改；见[执行记录](text-review-recovery-2026-10-20.md)。

2026-10-20 人工明确重提不限制尝试次数：既有cost-confirmation技术DTO增加可选resubmission_id，Router只转交Application。Application核验固定发布并从已保存失败证据建立新执行视图，在同一次提交内入队；不要求外部先调用recovery-preview，不重建投影。同一提交身份幂等，不同人工提交建立独立Run；来源、租户、checksum、已签发保护、无在途执行及原累计发送预算仍强制核验。新授权manual-validation-resubmission-v1由可信actor登记，旧授权与Run不改写。已核验继承链压平为根视觉引用，阶段发现按持久化连续阶段读取，不再硬编码6次。旧自动恢复契约及网络有限重试保持原语义；人工无限次不等于自动无限重发。

2026-10-20 共享模型客户端统一使用Settings的`medium`推理档，Chat Completions与Responses分别传递对应参数；独立验证脚本默认一致，可显式覆盖。未修改Prompt、输出契约或固定候选。恢复授权允许原授权耗尽后显式追加一个有界后继，保存完整前授权及可信actor/原因/失败前序；Application与预算事务共同核验，上限6次尝试，原发布累计发送额度不变，重复操作不增加次数。原Run及其预算映射不改写。已部署8服务同镜像healthy；真实medium文本仍HTTP400/upstream_error，累计9/24、尝试6/6后停止，未签发案例或激活，旧组合保持一致。见[执行记录](text-review-recovery-2026-10-20.md)。

2026-10-20 原发布恢复已实际执行：Repository窄范围失败证明经Application核验保存视觉、
OCR、checksum和原绑定后复用baseline；已核验固定案例manifest的历史目录逐项检查兼容性，
非封存回退仍限制最多3目录。8服务已部署，322项相关Mock/SQLite测试通过。
81项投影成功、字段签发完成；恢复检索通过，文本上游HTTP400后停止，累计5/24，
未授予案例签发或执行切换，旧正式组合consistent。客户端7200秒仅增加等待，不增加重试。
真实结果及剩余外部阻断见[执行记录](text-review-recovery-2026-10-20.md)。
后续恢复补齐单次文本失败的Repository执行证明，Application逐级重验继承视觉的
原执行、绑定及baseline；只接受原第2次尝试，拒绝循环、漂移及缺失来源。
278项相关Mock/SQLite测试通过，不放宽模型契约或自动重试资格。
现有集中恢复API可选additional_attempts/reason，仅原第3次且原视觉证据链完整的
案例文本失败可获一次最多3次的显式追加授权。Application固定可信actor、前置引用、
原因和上限至checksum Artifact；后续预检继承上限，重复操作不扩大次数。
默认恢复仍3次，发布累计预算不变；Router只转交Application，不直接修改事实。
追加授权经ModelCallRepository Port传到PostgreSQL同一预算事务，固定阶段尝试上限和
原失败前序；不能借授权扩大发送额度。显式费用确认可恢复尚无Run的确定性入队，
沿用同一幂等身份；未知执行仍只查询，不自动重复调用。
上述恢复能力已部署，相关322项定向用例分批通过；用户授权的本轮3次串行文本
均返回上游HTTP400，视觉新增0，累计8/24，最终尝试上限5已耗尽后停止。
8服务同镜像健康、旧正式组合consistent；字段已签发、案例未签发，未执行切换。
具体400拒绝原因未保存在网关元数据中，不能以预检通过替代模型验收。

视觉v5技术传输从当前Schema生成必需字段键对象，接收时转换为原内部evidence列表；
历史列表继续读取，重复JSON键拒绝，不补造业务证据。两类Provider共享契约，
Prompt版本进入原发布快照；原失败、费用授权及业务Entity不迁移或改写。
发布服务读取checksum核验后的签发绑定，为已安装的v4／v5构造执行内只读核验器，
按原Prompt重新校验完整证据、来源及活动组合；其他运行版本漂移继续拒绝。
可信isolated_binding_scope将原签发Prompt交给视觉Provider，旧正式提取继续执行v4，
候选按新v5独立验收；默认严格验收不接受旧Prompt资格。核验器不修改共享服务运行版本。
配对切换仍分别要求旧组合完整核验和新组合独立签发，失败可恢复旧契约。
数据流为bootstrap配置→Application签发核验／可信上下文→Provider版本化Prompt与Schema，
不修改Entity、Workflow或业务表，不把v4／v5当作验收等价。
见[修复与验证记录](vision-evidence-required-keys-2026-10-19.md)。

本次迁移实现已部署，386项回归通过；独立授权的新发布实际视觉18键契约通过，
合并文本复核遇到Cockpit上游502／400后停止，预算2/24，未签发或切换。
旧正式组合consistent，新增别名仍待发布；HTTP200、契约通过与发布验收资格保持独立。

2026-10-19 本地运行模型按用户要求切换为gpt-5.6-luna，沿用原Chat Completions Provider，
不调整Prompt、业务契约或Workflow。验证脚本模型参数显式传递，独立连接不授予发布验收资格；
模型漂移仍须独立快照及费用确认。见[执行记录](luna56-catalog-activation-2026-10-19.md)。
新身份正式视觉输出漏一项证据，原覆盖检查阻断；受控响应留存checksum已核验。
模型连接、响应契约、索引验收及正式使用保持独立状态，不因HTTP200提前切换。

## 视觉响应契约诊断与留存

共享`build_extraction_result`保留原不变量并输出有界规则、字段路径、观察序号及预期。
新Provider错误码使用`vision.response.contract_invalid`／`vision.remote.*`／`vision.input.payload_policy`，
Application共享分类兼容历史码，不修改历史或扩大恢复资格；页面标注历史码及规范化类别。
`bootstrap → ModelCallRecorder → ModelResponseArtifactStore`统一组装，
Application服务复用`FileStorage`及`StoredObjectRepository`保存最终响应全文和checksum，
绑定可信租户／Run／执行／调用／尝试，沿用派生文本保留策略。
常规日志记录阶段、具体校验规则及Artifact引用，不存认证信息、Prompt或推理轨迹。
留存失败只记录缺口，不触发重发，不改变原发送预算；不进入GraphState，不新增业务表。
集中发布仍核验固定快照、两类签发和完整配对；实际部署及激活状态见
[实施记录](vision-contract-catalog-activation-2026-10-19.md)。
本轮第三次正式尝试返回上游HTTP400；预算3/24但Run尝试上限已耗尽，停止发送。
候选未签发或激活，旧完整组合保留；错误展示和日志改进不授予新的恢复资格。

2026-10-19 项目诊断按固定远程错误码区分过载、网关无账号与流失败，诊断包保留受限技术引用。
独立 `diagnostics.cockpit` 标准库CLI只读Cockpit保存配置及SQLite元数据，不读取请求正文或凭据，
不接入业务Router／Workflow，不改变第三方状态；保存配置与运行加载、客户端发送与上游尝试分别呈现。
独立验证脚本保留逐次技术结果及时间窗口，无响应请求ID时不宣称精确身份关联。
104项Mock／SQLite测试通过，真实文本2次后因无账号停止；仅工作区实现，未部署。
外部阻断及操作入口见[诊断记录](cockpit-diagnostics-repair-2026-10-19.md)。

2026-10-19 本地协议重试决策位于基础设施 `QwenRemoteClient`：仅明确429／503过载可重试，
共享发送预算、持久化审计与SDK零重试不变；支持Retry-After与有界退避抖动。
无账号、超时和流中断停止重发，本地视觉Provider同步禁止断连缩图恢复。
原千问路径不变，不改变Application Port、Entity或Workflow。
独立脚本显式控制重试数与超时，不能限制Cockpit内部重试；尚未部署。
真实测试文本2次后因路由无账号停止，视觉0次，见[验证记录](local-codex-bounded-retry-2026-10-19.md)。

2026-10-19 发布与恢复：Router → CatalogPublicationService → 现有学习／投影服务及Port。
preview-latest重新读取有效批准来源并固定当前运行版本，复用正常预览与创建，不从旧发布复制授权。
上下文修订追溯只加载同租户、Schema和标签范围的有效审批来源，核对候选身份及明确替代关系；
历史来源仅供证明，不加入有效规则。失败恢复在候选签发绑定内重核验固定模式，
提交通过SQLAlchemy短事务CAS核对失败快照、案例指纹及准入revision，保留attempt与失败审计。
不新增业务表、公开租户参数或Workflow节点，不调用视觉／文本模型；重新排队不授予业务通过资格。
部署、真实新请求及费用边界见[实施记录](publication-restart-recovery-2026-10-19.md)。
独立运维步骤脚本经可信登录调用既有API，先排他保存步骤报告再发送；费用动作要求显式授权标志，
重复报告只读返回，未知结果不重发。两阶段仍由服务端发布身份共享预算，不新增授权旁路。
本次真实字段验收首次视觉调用返回503过载，保存Run为failed，累计预算预留1/24；
未进入文本／案例验收或切换。HTTP请求完成与验收成功保持独立，不放宽正式发布门禁。
恢复预检经集中服务固定前序Run及引用，追加最多两次尝试阶段，不覆盖首次失败阶段。
预算Repository在同一事务核验失败前序、租户、租约及尝试数，所有尝试共享原累计计数；
独立验收入口从前序Run读取预算绑定，不能通过省略发布参数绕过累计限制。
恢复实现已部署；第二次真实视觉请求返回502/upstream_stream_error，两个失败Run均保留，
累计reserved=2、remaining=22，未进入后续阶段。此结果只证明恢复及预算链生效，不证明模型验收通过。

2026-10-19 本地兼容模型通过 `QwenRemoteClient` 的 `openai_chat` 协议接入，
保留可选 `openai_responses` 和原千问协议，类名及Port保持兼容。
当前请求使用实际模型 `gpt-6.1-sol`、`reasoning_effort=none`、`store=false`，
不发送千问专用 `enable_thinking`，保留Chat Completions图片消息和JSON Schema。
协议与推理档纳入本地请求摘要；Responses分支使用 `reasoning.effort`。
`responses.py`转换文字／图片消息，
只映射完成的结构化文本及usage，拒绝refusal、未完成或空响应，不保存推理轨迹。
bootstrap统一组装，调用预算、限流、超时及字段Validator继续生效；审计Provider为local_codex。
凭据从进程环境／Windows当前用户环境读取；Docker由运维脚本仅注入进程环境，
本地模式仅允许回环或host.docker.internal端点并禁用环境HTTP代理，不回退使用千问Key。
模板仍保留原千问配置；本地.env四个模型入口覆盖为Luna，BGE保持不变。
新模型不加入千问快照等价白名单，不改历史签发、不自动重新验收或切换索引。
真实验证与部署状态见[本地Luna迁移](local-luna-provider-2026-10-19.md)。

2026-10-19 发布快照模型替代采用共享 `model_alias_runtime_versions_compatible`，
策略 `qwen-flash-snapshot-substitution-v1`。用户明确授权的两个名称仅在
`vision_model`／`matching_model` 中可互换，其他键值及键集合必须一致。
集中发布先执行原预览和完整资格校验，再以临时比较视图核对原快照digest；
不更新持久化快照、阶段、签发、模型调用事实或累计预算。
签发运行时、配套字段签发引用及隔离验收读取共用此策略；新 Run 及 Provider 审计
仍使用真实配置和真实请求模型名。未知模型、Schema／Prompt／策略、目录、来源、
索引或预算漂移不能借模型替代放行。详见[兼容修复记录](model-alias-publication-2026-10-19.md)。

2026-10-19 模型配置快照固定为 `qwen3.7-flash-2026-07-15`，涉及 Settings 中视觉、
字段匹配、查询改写与质量评估四个模型入口及对应环境变量；Provider 与 Port 不变。
历史 Run、签发和发布快照保留原模型版本，运行兼容仍沿用既有发布策略，
不通过修改历史版本或自动重新发送验收请求迁移。配置校验不代表远程模型可用性验证。
本轮64项配置及发布兼容测试通过；8个既有应用容器已更新并核验四处生效模型及健康状态，
同镜像 `sha256:3a4f22e245421812a5a4b9a6720023acda542ce6954ae7b847419ee710ce1749`。
修改限于 `.env`、`.env.example`、Settings、配置测试及说明文档；依赖仍由 bootstrap 组装。
未执行收费可用性验证、历史验收重跑、目录切换、数据迁移或 Git commit。

2026-10-19 发布查询与操作核验分离：既有 GET 经 Router 调用
`CatalogPublicationService.read_overview/read_status`，仅查询租户隔离的签发 Artifact、
活动目录／索引元数据、幂等阶段及运行状态；不扫描案例来源、Gold、OCR 或重算模型效果。
`AccuracyPublicationService.describe_record` 复用严格入口的签发结构校验，
但不是当前资格凭证。返回 `verification_scope=saved_metadata`，来源未在 GET 中重验。
验收执行进度使用 `CatalogAccuracyValidationService.read_status`；执行完成但未签发为
`awaiting_issue_check`，不得解释为验收通过。写操作及正式提取继续走原完整校验路径，
不使用展示结果授权。前端概览与列表独立加载，部分失败保留成功数据；无新增 API 或业务表。
验证及部署状态见[读取修复记录](catalog-publication-read-performance-2026-10-19.md)。

2026-10-19 配对切换及旧组合补偿复用`released_runtime_versions_compatible`，仅允许历史组合的
vision_model／matching_model替换，其余契约仍精确一致；旧签发与来源仍完整核验，新目标签发保持严格校验。
Application集中发布状态仅在rolled_back时继承该旧组合兼容，不能用它绕过新目录验收。
当前已批准别名激活的实际结果见[激活记录](catalog-alias-activation-2026-10-19.md)。

## 字段目录集中发布（2026-10-19）

字段目录页通过治理Router调用`CatalogPublicationService`；依赖由`bootstrap.py`统一组装。
Application复用`FieldAliasLearningService`、字段／案例索引投影、现有准确性验收和
`PairedIndexPublicationService`。规则身份由`catalog_rules.alias_signature`统一计算，包含字段、
规范化标签、正负向及上下文约束；原审批引用保留，不将副本数量当成新增规则数量。
批准、目录活动与正式发布是独立事实，Application核验正式签发绑定后才返回正式使用状态。

固定快照和分阶段结果存入租户隔离的现有幂等仓储，验收和签发继续使用已有Artifact；
不新增业务表、Entity字段或Workflow节点。收费阶段必须单独授权；状态查询／恢复只读取已保存事实，
结果未知时不接管执行锁、不重新发送模型。输入、Provider版本及请求限制变化使旧快照失效。
未使用草稿作废由仓储事务锁定目录，检查索引、评估、合并来源及发布快照引用并保存治理审计；
0068只扩展审计action约束，已发布目录不能通过草稿入口作废。

跨进程暂停、在途任务检查及配置同步由内部`CatalogPublicationRuntime` Port承担，浏览器不能提交
这些可信事实。异步提取模式由bootstrap装配SQLAlchemy生产适配器，使用现有幂等表保存技术控制、
共享发布引用与服务心跳；同步开发模式仍失败关闭。入队与暂停共享租户事务锁，已接收批次可继续排空。
正式绑定、记忆应用及治理读取最新共享引用，不继承进程启动时的陈旧配置。
先核对入口排空及三个角色的协议／版本心跳，再调用既有配对切换；交叉核验活动目录、字段索引及正式发布绑定，
失败执行旧组合补偿，未知或补偿失败保持阻断。完成后的读取同样重验当前绑定，不能沿用旧成功状态。
字段与案例验收Run绑定同一publication预算，累计预留与原逻辑请求最多3次限制在同一发送事务扣减；
恢复、替换模型或请求身份不能扩大累计额度。默认24次预留，不代表已获费用授权。
切换完成／旧组合补偿完成保存独立证明，恢复只采用已持久化证明，不以观察到旧组合代替执行完成。
接收恢复失败显示waiting_resume，保持阻断；未知切换不抢占，补偿核验后可同身份恢复到rolled_back。
依赖方向为Application Port→Infrastructure实现，由bootstrap统一组装；不增加业务表、实体字段或Workflow。
授权迁移及部署的实际状态见[生产接入记录](catalog-publication-runtime-2026-10-19.md)，本轮无真实模型验收，
未切换正式组合、未改变记忆`apply`。前阶段记录见[集中发布实施记录](catalog-publication-2026-10-19.md)。
0068已执行，API及两个相关Worker已同镜像健康部署；三个角色的共享协议与运行指纹一致。

2026-10-18 正式提取发布绑定增加受控模型迁移兼容：`vision_model`与`matching_model`变化时，
仅在活动字段／案例索引、目录、manifest、projection、Schema、策略、Prompt、OCR及预处理版本
仍一致时复用已签发组合；其他运行时漂移继续阻断。该兼容只用于正式`released_memory`读取及审核来源复核，
目录验收、签发和索引发布仍要求完整运行时版本一致。API与Extraction Worker已同镜像部署。

2026-10-18 全证据文本复核v4已接入Application组包和Provider契约。当前摘要会同时携带视觉结构化表达、全部原始OCR观察、当前候选、18字段门禁摘要和活动语义目录；`oNN`观察引用只能在固定Run、checksum、页码及来源范围内由服务端重新核验，不能直接授予通过。原候选为空时，仅在唯一结构和值等价门禁成立时生成临时候选并重新绑定；历史v1/v2/v3 Artifact保持兼容读取。本次尚未部署、未新增真实模型请求。

2026-10-18 工作区新增共享标签片段解析与版块边界修正，尚未部署。
Application的label_fragments与current_layout为OCR关联提供片段、区域和角色证据；
field_association_contract只允许唯一真实来源互证无独立取值主张的重复标签，保留跨范围及角色冲突。
text_review_batch先分配完整当前竞争组，再装载历史模式，预算诊断和策略版本保存到既有Artifact。
review_presentation统一只读展示阶段、主阻断与金额依赖；Router只序列化Application结果。
不新增Entity、业务表、Workflow节点或模型阶段，依赖仍由bootstrap组装。
两样本回放不改历史数据，不等于新线上模型验收；见[本轮实施记录](label-layout-review-2026-10-18.md)。

2026-10-18 Application共享语义复核v3区分搜索候选、有效表达及模式建议。
bootstrap注入独立语义开关；Provider仅返回当前候选引用及有界关系，不生成业务值。
Validator重验表达证明及来源后构建临时比较视图，原始冲突不改写；v1/v2保持兼容。
API、提取Worker与批次Worker已同镜像健康部署并开启语义开关，文本enabled、记忆apply不变。
保存响应及独立Mock回放不等于真实v3模型验证，见[实现及上线记录](semantic-text-review-2026-10-18.md)。

2026-10-17 新增Application执行内优化作用域，由bootstrap注入API提取服务及单次Worker。
不可变证据复用与动态授权分离；同批投影核验在退出前重验，目录读取作用域仅包围单批核验。
内部准入Port增加批量读取；检索按脱敏完整查询批量本地向量化，不改变候选及门禁。
模型返回后独立重查模式来源和正式发布组合。审核恢复及事件在单次读取内批量装载；
bootstrap注入执行开关回调，Infrastructure不导入Application Service实现。
运行状态与最新恢复三列在优化分支使用单条租户限定查询，不加载完整审核JSON；
来源对象每次重查状态，只有解析缓存未命中才读文件并校验checksum，关闭开关保持原路径。
231项定向回归通过，来源与检索基准分别降低41.1%与59.5%，18字段门禁一致，三服务已同镜像健康启用。
优化开关模板默认关闭，当前业务环境开启；文本enabled、记忆apply及发布引用不变。性能与上线状态见
[执行内优化记录](execution-optimization-2026-10-17.md)。

2026-10-17 最终状态：新目录、字段／案例索引已整组签发激活，正式文本复核为`enabled`，记忆`apply`不变。
MemoryGovernanceService的四个单索引激活／回退入口先核验当前正式签发组合，拒绝拆组目标；
可信PairedIndexPublicationService继续负责完整配对切换、幂等及补偿，依赖由bootstrap组装。
指定图片正式新Run已走通视觉、合并文本、最终校验和待审持久化：12字段通过、6字段待审。
见[最终执行证据及限制](readonly-pattern-publication-2026-10-17.md)。下文各阶段off及阻断说明保留历史语境。

2026-10-17 Domain `field_label_matches` 统一日期标签的精确业务前缀及受控后缀等价，供目录召回、
OCR标签识别、字段评分及模式标签资格共用。关联策略v3进入复核身份，不更改Schema或评分阈值。
可信发布脚本经认证上下文调用现有Application Service，投影、正式验收与激活仍独立受控。
已发布目录的显式恢复复用同一投影事务并保留首次发布事实；发布脚本禁止破坏现有正式双索引绑定。
日期视觉类型只根据同页唯一、可读且可解析的当前证据统一到Schema日期类型，不补造来源。
见[规则、验证及发布状态](date-label-publication-2026-10-17.md)。

2026-10-17 已验证SemanticContext路径经共享绑定Service进入本地召回与重排，前端摘要复用同一路径。
候选案例验收固定已签发字段索引引用，普通正式提取仍要求活动组合一致。
PairedIndexPublicationService由bootstrap组装，依赖现有投影Service、幂等Port及Artifact；
发布意图先落账，跨存储切换失败整组补偿，运维负责入口暂停和发布配置同步，不新增业务表。
已完成发布的显式rollback仅恢复保存的旧签发组合；未完成操作不夺锁。report只读结果与发送审计。
inspect-validation只读保存阶段和模型发送审计，区分提取完成与验收签发；issue先读取资格状态，
未满足签发门禁则保存阻断，不切换索引。当前真实验收无记忆实际应用，旧组合及业务off保持。
可选保存OCR复用仍经过原件、Artifact及页坐标校验；单次Worker无额外任务轮询及自动重试。
见[实施状态与约束](paired-index-publication-2026-10-17.md)。
后续共享模式服务保留已通过字段的完整值盲竞争组，仅对已接受的同一实际关联应用排序，
不改变值、来源、评分或确定性决定；NULL、硬失败与远程限制仍排除。策略身份独立版本化。
见[只读边界及执行状态](readonly-pattern-publication-2026-10-17.md)。

2026-10-17 共享来源契约只允许已接受的实际字段关联声明值框占用，文本建议及最终Validator共用。
字段语义评分读取已验证的量化结构分项，保留权重、阈值及治理约束；日期策略及关联策略进入复核身份。
零模型回放已改善至7字段通过，发布门槛未达到，业务保持off；见[依赖与剩余阻断](association-release-2026-10-17.md)。

2026-10-17 18字段汇总文本复核v2沿既有提取及检索回边执行，Application统一组装18字段摘要与完整竞争组，
共享载荷供预算和Provider使用，结构化返回保存后再逐字段核验短引用；bootstrap注入既有Artifact服务。
脱敏字段保持只读，来源、评分及最终Validator独立；业务配置仍为off。
见[数据流、验证与剩余限制](text-review-v2-2026-10-17.md)。

2026-10-17 独立文本复核验证脚本通过 bootstrap 复用 Application Service、Artifact、幂等及模型发送审计。
普通业务保持 off；shadow 的真实建议持久化后仅离线模拟 enabled，禁止再次访问 Provider。
不创建普通提取任务、不写历史业务或检查点；见[验证数据流与限制](text-review-verification-2026-10-17.md)。

2026-10-17 受控文本复核沿现有 extract_invoice 节点及记忆检索回边执行，不新增 Workflow 节点。
Domain value_normalization 提供版本化比较/展示规则；Application ControlledTextReviewService
复用 IdempotencyRepository 原子领取并保存完成响应，bootstrap 单点组装。来源失效、输入漂移、
执行结果不明均保守降级，不重置模型发送预算。审核 API 增加可选复核诊断，单张/批次分别展示。
新配置默认 off，shadow 只记录建议；不替代现有字段评分、来源门禁或 Validator。
见[完整契约、恢复限制及验证边界](controlled-text-review-2026-10-17.md)。

2026-10-17 OCR比对仅在currency字段对已规范化括号两侧的排版空白消歧，不将不同币种、符号和代码当作同义。
审批详情沿ReviewTaskService读取可信当前提取快照，返回可选page_quality，不新增业务Entity字段。
前端dataPresentation组合已保存字段规则、标签评分及比对摘要，分别说明评分不足、异值和金额组依赖；
单张／批次入口只导航到原有审核控件，不隐式填写映射、关联、原因或审核决定。
原图为审批网格的独立sticky项，ResizeObserver复测渲染尺寸；自然尺寸与保存页尺寸相符时才高亮。
见[数据流、验证及历史边界](review-eabb-2026-10-17.md)。

2026-10-17 共享current_layout先以同行和独立列行见证验证无冒号元数据行，保留括号限定词；
并排角色标题通过中心带和真实标签列限定区域，避免图标缩进造成购销串位。
FieldPatternMatchingService按评分选择完整字段竞争组，不裁掉同字段的真实竞争值来制造唯一性。
保存证据回放独立报告当前重建门禁和保留旧冲突后的门禁，不修改业务事实或正式来源资格。
未知标签的值类型复用Domain金额和日期解析器，不改OCR原文或字段评分；
field_association_contract仅以同页同范围的唯一保存汇总行核验纯标签，无值的旧观察不授予来源资格。
其他同名汇总框、异常、类型及结构失败仍阻断；候选预算诊断不等同于取值冲突。
见[同图回放与剩余审核](layout-comparison-2026-10-17.md)。

人工确认后的别名候选生成复用同一 Run 的最新完成审核恢复快照，校验租户、Run、文档和字段范围后读取保存的
字段绑定。候选只在唯一标签、唯一值框和完整结构关联成立时提交，准入不直接批准别名或激活语义索引。
日期、空值、未识别值、角色冲突及多来源竞争继续阻断。审批原图高亮根据原图尺寸、渲染尺寸和 contain 留白
计算，无法验证页面尺寸时不伪造精确定位；准入详情默认折叠完整坐标和诊断。

重新审核质量评估复用MemoryRecoveryRepository的list_run_review_recoveries读取可信原始视觉证据，
逐项校验租户、Run、文档checksum、完成状态、案例成员和修订值；评估当前修订的Validator结果。
仅构造评估视图，不修改案例、审核或Run，不把human_correction改写成visual；真实缺证据仍失败，
存在原视觉证据也不替代新值的OCR关联及正式模式资格。

同框人工关联通过共享field_association_contract核验真实标签前缀、原框、范围及已保存候选片段，
不再仅按坐标将原始OCR框切换到文本不同的候选。原始OCR保持不变，完整来源资格独立校验。
取消选框同时清除观察和值框引用；文字审核可独立保存，不将失败关联静默提交为有效来源。

重新审核绑定校验失败沿用422响应，前端按固定原因展示直接处理步骤；API记录固定原因码和Trace，
不记录审核值、OCR文字或请求正文。选择值框不自动改写审核值，显式采用后需再次人工确认。

2026-10-15 重新审核由独立Application Service／Repository Port及两张技术表承接，复用现有
CorrectionApplier、字段绑定、Validator和审核事实恢复队列；来源撤回与准入挂起同事务，
新候选带修订身份并强制等待人工准入。历史业务结果及封存manifest只读，不增加Workflow节点。
共享单张／批次入口，见[数据流、停用边界及限制](review-revisions-2026-10-15.md)。

2026-10-15 当前OCR来源解析增加无冒号键值结构证据和表格边界诊断；回放只读取保存OCR，
不改写Run或准入事实，也不授予模式资格。审核详情通过可选diagnostics区分评分不足、值框缺失、
结构未确定和真实竞争。见[无冒号键值布局回放修复](colonless-layout-replay-2026-10-15.md)。

2026-10-15 异步审核入队对正式released_memory执行轻量已保存来源校验，不再读取完整放行成员。
现有队列事务持久化correction_json及幂等身份，可信审核人／租约／revision保持原契约。
Worker恢复前的完整load与执行资格门禁不变；入队成功不表示提取或记忆准入完成。
见[审核提交延迟修复](review-submission-latency-2026-10-15.md)。

2026-10-15 批次分发Worker同样通过ExtractionWorkflowService创建子票Run，必须与API及提取Worker
同步正式放行与双索引配置、发布快照契约；默认定向更新包含这三个应用服务，不更新GPU依赖。
批次分发仍调用单票Service，不绕过快照持久化或最终门禁。

2026-10-15 正式提取的发布快照只保留可信租户、目录、索引摘要与runtime，不继承验收执行身份。
放行校验异常在入队前传播，禁止将异常降级为无绑定Run；Worker仍完整读取并重核验快照。
历史失败Run与Artifact不改写，不自动产生新的提取费用。
见[排查、依赖方向与限制](extraction-binding-failures-2026-10-15.md)。

2026-10-15 案例索引详情增加兼容的summary_only查询，可信Router仍只调用Application Service。
摘要仅读取租户范围内登记状态与指标，不执行来源扫描或声明放行有效；旧默认详情保持完整门禁。
前端按需挂载案例验收组件、读取Gold原件，Milvus检查独立触发；不更改提取、签发和激活路径。
见[数据流与限制](case-index-lazy-loading-2026-10-15.md)。

2026-10-14 既有验收预检接口可选previous_run_id由Application Service核验持久Run绑定、
租户、预检引用、来源版本、Gold及目标，再经ExtractionQueueRepository只读Port核验
单个Vision逻辑请求3次transient_error、无成功响应/结果/审核、无运行租约。
合格时保存不可变独立尝试预检，包含旧Run、旧预检及链序号；原start接口仍需人工费用确认，
幂等Run身份由新预检摘要确定。每条链最多3次独立尝试，不清除旧预算，不改变Workflow或业务表。
见[入口和边界](validation-independent-attempt-2026-10-14.md)。

2026-10-14 CatalogAccuracyValidationService重试幂等scope将租户、索引、预检checksum
纳入单个SHA-256摘要，符合既有idempotency_requests.operation的128字符边界。
字段与案例验收共用修复，创建、读取及重试次数核对使用相同scope；非重试scope保持兼容。
不扩展表或修改Workflow、Gold、失败Run和模型预算。见[诊断记录](validation-retry-scope-fix-2026-10-14.md)。

2026-10-14 部署脚本区分整套start和定向update。update默认只构建一次应用镜像并为
API／Extraction Worker设置标签，再以no-deps、no-build、pull never更新所选服务；
其他Application Worker可显式选择。容器角色与依赖方向不变，GPU/OCR独立运行及缓存不改。
构建上下文排除OCR虚拟环境、日志、原件归档及外部参考。应用构建独立使用
invoice-intelligence-application docker-container Builder；关闭默认GC，部署成功后仅
清理此Builder非exec.cachemount缓存，目标2GB，保留pip下载缓存及其他Builder的GPU依赖；
该Builder不可用时改为清理当前内置docker驱动构建器的同类缓存，同样保留下载缓存。
旧应用镜像候选仅来自构建前明确应用标签及构建角色标签；所有容器引用、现有标签和
RepoDigest均保护，删除不使用force，不操作容器、数据卷或宿主文件。
首次使用需初始化BuildKit运行镜像及独立缓存；不自动清理其他历史Builder缓存。
依赖缺失需要显式准备；Docker不可用时无法验证实际占用或部署效果。

2026-10-14 验收失败重试经可信Router → 验收Application Service → 既有队列Port恢复
原start任务，绑定失败快照token和原Run，先写不可变Artifact／审计再CAS恢复技术状态。
仅无模型发送、结果和审核证据的失败可操作；保留attempt及模型请求身份，不改变Workflow。
同一预检快照最多3次人工重试，页面确认后才执行。见[保护与限制](validation-failed-retry-2026-10-14.md)。

2026-10-14 CatalogAccuracyValidationService提供内部状态校验扩展点；案例验收轮询仅核验
固定版本及Gold／原件，完整成员资格在启动、Worker及正式评估／签发重新校验。
Router仍只调用Service，不新增公开API或表；同步Worker的专用1MB来源报告读取契约。
失败验收不自动重建或覆盖，受控失败重试尚无入口。见[修复边界](case-validation-timeout-2026-10-14.md)。

2026-10-14 案例v3通过原治理Router → MemoryGovernanceService → ExampleIndexProjectionService
重新锁定目录、预检280条来源并登记90条合格成员；本地BGE派生投影90条indexed、失败0，
封存后完整性校验healthy。旧v1/v2状态及摘要不变，不修改业务代码或历史审核事实。
实际apply仍受AccuracyPublicationService的当前版本、活动状态及有效租户验收引用约束；
页面激活不写入运行环境放行引用。见[构建及启用边界](case-index-v3-build-2026-10-14.md)。

2026-10-14 人工来源修订在存在独立重校验时，以服务端计算的scope摘要隔离Artifact身份，
同scope提交幂等且不可覆盖，不同目录／策略快照保留独立对象；读取优先当前scope，兼容旧v1/v2。
Router仍只调用Application Service；不增加表、不修改Run、审核及准入事实。
受控批量脚本按Run复用本地重评分，只提交唯一可修订观察及真实标签／值框，远程模型调用禁止。
CurrentEvidencePatternSource的框位检查接受有限int/float，与Domain BoundingBox契约一致；
不改原始坐标，布尔、非有限值、负坐标和零／反向面积仍拒绝，模式不携带绝对框位。
本轮280条来源复核最终90条eligible、190条blocked，资格新增不触发索引登记或激活；
旧v1/v2成员及封存摘要不变，正式记忆保持shadow。
见[复核记录](source-bulk-revision-2026-10-14.md)。

2026-10-14 ExampleIndexProjectionService来源预检保持每页100条，将成员总上限调整为1000，
与既有成员操作边界一致；独立来源报告及仅合格成员投影规则不变，原幂等请求可恢复。
DocumentArtifactService来源报告使用专用1MB读写边界，其他验收Artifact保持64KB；
不改变checksum、租户、保留期或不可变对象校验。
见[构建记录](case-index-build-2026-10-14.md)。

新案例v2由280条批准来源重预检仅登记9条有效成员，自动封存后manifest健康；
旧10条成员中9条通过保存证据独立重评分恢复，原审核不覆盖。AccuracyPublicationService
签发来源复核按锁定Schema查询活动字段索引，防止跨Schema查询或漏参数500。

2026-10-14 MemoryAccuracyValidationService活动字段索引查询显式绑定Schema：预检取服务端
runtime，启动复核取不可变binding，并先执行verify_pins。修复调用契约，不改变发布权限
或索引成员。见[记录](memory-validation-schema-fix-2026-10-14.md)。

2026-10-14 经现有Router／Application Service完成27个有效来源目录的摘要锁定合并，
新非活动字段索引投影18字段且manifest健康检查通过；本地BGE生成派生向量，未改变
准确性签发与事务激活门禁。见[生成记录](field-index-generation-2026-10-14.md)。

2026-10-14 同义标签发布文案由完整约束与当前目录定义比较产生，缺约束显示待核对。
仅调整前端派生状态，不代替后端目录／索引事务发布核验。见[操作记录](alias-publication-wording-2026-10-14.md)。

2026-10-14 FieldAliasLearningService在候选写入前跳过本字段标准名称；人工关联事实仍由
FieldSemanticBindingService保存。标注送审使用既有标准名冲突契约，前端按Schema定义
过滤本字段标准名称历史候选，不改Repository审计或跨字段冲突。见[记录](canonical-alias-skip-2026-10-14.md)。

2026-10-14 冲突导航增加只读evidenceId，经App传入MemoryAdmissions，按详情已返回的
observations定位显示，不替换主来源或赋予修订资格。冲突证据增加候选当前治理状态，
来自既有Repository读取结果，区分历史拒绝映射与当前有效别名；门禁保持不变。
见[补修记录](conflict-evidence-focus-2026-10-14.md)。

2026-10-14 FieldSemantics批量治理由前端固定候选快照，aliasBatch串行调用原decideAlias，
每条仍通过既有Router和Application Service检查可信租户、权限、revision及冲突门禁。
确认结果后刷新候选及目录；结果未确认、权限失效或页面离开停止后续发送，不自动重试。
见[实现与限制](alias-batch-governance-2026-10-14.md)。

2026-10-14 冲突来源导航携带exampleId／runId；MemoryAdmissions等待初始列表完成，
经既有example及admission接口定位案例，并用请求序号丢弃过期导航结果，滚动至详情。
SourceRevalidationService缺少有效活动索引时返回独立门禁原因，不绕过失效保护。
见[诊断记录](conflict-source-navigation-2026-10-14.md)。

2026-10-14 FieldAliasCandidateResponse增加可选context_anchors，Presenter直接映射已有
Domain约束。FieldAliasList仅按响应的Schema、单据类型、字段、标签、正负向及完整约束
分组展示，原ID与revision仍用于治理写入；未新增Service、表或改变审批门禁。
见[说明](alias-grouping-2026-10-14.md)。

2026-10-14 ConflictGovernance依据后端冲突状态显示下一步：已关闭记录仅指引独立来源复核，
不重新开放治理决定；待处理记录仍保留证据、快照及唯一字段门禁。仅前端提示变更。
见[核对记录](conflict-closed-guidance-2026-10-14.md)。

2026-10-14 原图跟随审核采用前端CSS sticky。ExtractionWorkbench仅吸附原图区，
InvoiceBatchWorkbench将已有嵌入审核组件置入ticket-data，使原图的吸附范围覆盖审核。
继续复用原图片缓存、定位和Run隔离，不改变API、审核提交或依赖组装。
见[实施记录](review-preview-sticky-2026-10-14.md)。

2026-10-14 CatalogMergePanel负责目录合并的展示、局部搜索及筛选，通过事件通知
FieldSemantics页面；父页面仍持有选择、预检、草稿和API状态，沿用原幂等及版本检查。
筛选不改变已选来源；选择变化继续使旧预检失效。没有新增接口、依赖或业务写入路径。
见[布局实施记录](catalog-merge-layout-2026-10-14.md)。

2026-10-14 自动准入和人工批准共用 AdmissionAliasLearningService 后置候选提交。
服务通过 BusinessQuery／Document Ports读取保存来源，经 Codec恢复真实字段关联，
复用 FieldAliasLearningService 创建pending候选及幂等支持，独立Artifact记录成功结果。
确认值正确可触发低分关联的别名送审，不授权标签、模式或目录发布；日期、空值及未识别排除。
提交失败独立于准入和投影，可由批准重放或来源重新校验补试；详情读取不写候选。
没有新表、Workflow节点、模型调用或历史批量回填。见[实施与限制](admission-alias-learning-2026-10-14.md)。

2026-10-14 目录发布关系由FieldAliasLearningService只读比较同租户、当前Schema的批准来源
与活动目录完整约束，Repository返回现有activated_at，Router只展示可选摘要字段。
前端按该摘要筛选及默认选择，不改变合并、发布或来源资格门禁，不新增业务表。
见[发布关系与限制](catalog-publication-display-2026-10-14.md)。

2026-10-13 目录准确性验收通过 OCRReadinessProbe Application Port 检查依赖，
bootstrap 复用现有 PaddleX Adapter；限时限长读取 OpenAPI，不发送原件、不执行推理。
预检及启动检查 OCR，正式目录验收 Worker 在模型发送前再次检查；普通单票和批次
保持既有安全降级。准确性签发区分缺保存 OCR、目标未自动通过和 baseline 退化，
保留人工来源不得证明自动准确性的门禁。就绪检查只能证明端点可访问，不能保证后续推理成功。
历史验收读取不依据当前健康状态改写证据，不重试旧 Run，不修改评分、Schema 或 Workflow。

2026-10-13 千问模型默认值和本地环境配置统一为用户最新指定 `qwen3.8-max-0902`。
仍由Settings → bootstrap → 既有Provider Ports注入，未修改Workflow或Schema，
Embedding/Reranker及禁用Provider不受影响。新运行记录使用新模型，旧Run和验收绑定保持
不可变；版本漂移按原门禁要求重新预检。未通过付费调用验证新模型可用性。
用户撤回额外日志补充，客户端、日志格式及Trace诊断恢复本轮修改前状态。

2026-10-13 目录验收审计约束补修：GovernanceAction、ORM检查约束及0065迁移统一允许
create_catalog_validation / issue_catalog_acceptance。审计仍在入队前持久化，失败不启动模型；
旧不可变审计保留，降级存在新动作记录时拒绝。未改变业务Entity或Workflow。

2026-10-13 目录验收由 field-semantics Router → CatalogAccuracyValidationService →
既有 Gold、Artifact、Idempotency、ExtractionWorkflowService 与 AccuracyPublicationService 完成。
bootstrap 共用排队提取服务；不可变预检和 Run 绑定保存于现有 Artifact，现有幂等记录锁定
每快照唯一 Run，绑定先保存再入队。Worker 从该 Run 读取固定目录／索引并核验摘要，
普通提取不切换租户配置。详情只读，真实执行和签发分别由用户发起；人工改值不能替代
自动准确性证明。激活仍走原事务，不启用案例索引或 apply，不新增表和 Workflow 节点。
见[入口说明](catalog-accuracy-entry-2026-10-13.md)。

2026-10-13 IndexGovernance在激活字段索引前校验原API验收引用格式及发布原因；
仅防止无效请求，不生成验收事实。原Application Service仍验证真实Artifact及版本绑定。
见[激活诊断](semantic-index-activation-2026-10-13.md)。

2026-10-13 准入来源筛选调用SourceEvidenceRevisionService.summarize_status，沿用统一资格判定，
只在决定修订状态时计算必要可行性，不生成详情选项、待发布标签或加载资格展示Artifact。
OCR复用通过ContextVar限定在单案例调用，结束／失败后释放，不保存跨请求状态缓存。
usePagedResource增加可选latestOnly，仅准入列表启用，默认串行语义不变。
见[性能修复](source-status-filter-performance-2026-10-13.md)。

2026-10-13 SourceEvidenceRevisionService保存选框时与原预检使用一致的OCR回退条件：
旧观察无匹配审核值且所选引用不在旧框列表时，读取原受控同页／范围保存OCR；
引用和值校验后仍执行统一Validator。前端按固定业务错误映射提示；API拒绝日志不保存原值。
见[修复记录](source-revision-reference-fix-2026-10-13.md)。

2026-10-13 合并预览响应附加真实锚点、来源引用及effective_sources，来自原Application Service，
前端仅对有效来源作分组比较。冲突、摘要及发布门禁仍由原Service判定，读取不写治理事实。
见[实现范围](catalog-merge-diagnostics-2026-10-13.md)。

2026-10-13 准入GET新增可选source_evidence_status，Service按只读来源解析结果跨底层游标分页筛选，
每批20、最多4个并发，不持久化读取结果或修改准入；列表响应增加可选来源状态。
预检状态与正式eligible分开，未筛选时保持旧查询。见[实施记录](admission-source-status-filter-2026-10-13.md)。

2026-10-13 独立运维脚本通过真实OIDC身份调用已有来源修订Application Service，
仅在观察、标签引用、有效值引用均唯一时提交，保持服务器完整校验及独立Artifact审计。
不自动批准别名或赋予模式资格，修订后再次读取正式结果。见[结果](unique-source-revisions-2026-10-13.md)。

2026-10-13 前端准入决定通过原governanceApi调用，单条等待30秒、批量120秒；
普通读取仍为5秒，不改变后端事务、幂等、revision或Worker评估流程。
超时只提示核对状态，不自动重发。见[记录](admission-reassess-timeout-2026-10-13.md)。

2026-10-13 全局MISSING_FIELD在Schema存在空值时映射到对应字段，原异常保持只读；
逐字段人工确认后不再产生不可操作的全局任务。保存事实恢复契约核对空值人工证据、
确认字段覆盖与原／审核值一致性，未审核字段仍进入既有Validator。
依赖保持Workflow／Application Service → Application Ports／Domain，不授权准入或投影。
见[实施记录](missing-field-review-recovery-2026-10-13.md)。

2026-10-13 image_resolution只作质量诊断，不参与Validator评分／路由／审核原因；
batch_native_resolution_low保留技术异常但不创建文档／字段阻断，也不单独触发父页OCR回退。
MemoryQualityValidator的分辨率signal为warning且score=null，不构成准入硬失败或质量扣分。
字段可读性、清晰度、框／结构、角色、共享框及多源冲突门禁保留；原生尺寸不修改。
旧审核／评估事实保留，不自动批准或创建索引。见[实施记录](resolution-advisory-2026-10-13.md)。

2026-10-13 Validator将两项批次质量异常映射至具体字段裁决；审核后的human_correction证据复用原规则，
其余文档异常仍走独立门禁。原native尺寸、清晰度及异常不修改，不产生模式资格授权。
reviewed_revalidation_contract由恢复Service和WorkflowRunner共用，限定完整审核后的质量／提交异常恢复。
仅确认正确没有CorrectionEvent时，必须具备当前Schema全部字段的明确确认、可信身份及一致持久化快照。
经Application Service返回现有Validator，不重跑识别或审核节点。见[实施记录](batch-quality-review-recovery-2026-10-13.md)。

2026-10-13 BatchReviewDialog用四列承载字段、当前值、证据摘要和审核操作，修正值按决定展开。
ReviewFieldEvidence只消费字段及保存证据，完整原因和来源按需展开、内部限高滚动，定位事件仍交由父组件。
前端展示不修改Application、Entity、租约、可选框和审核提交契约；标签辅助证据逐项折叠。
长值可查看全文，移动布局覆盖全局表格最小宽度及旧review-controls网格，避免局部横向溢出。
见[实施记录](batch-review-display-2026-10-13.md)。

2026-10-13 边界Provider将同一完整Schema用于system指令与response_format，显式约束JSON对象和几何语义。
仍严格拒绝非对象、缺字段、越界及重叠，不对模型响应猜测补齐。
前端boundaryFeedback只对needs_review文件显示分类型提示；确认后的历史error_code保留但不持续告警。
未进行新远程模型验收，返回稳定性未证明。见[边界契约记录](batch-boundary-contract-2026-10-13.md)。

2026-10-13 InvoiceBatchWorkbench以独立watch源监听batch_id、item_id和document_id，避免轮询换对象时重载原图。
previewCache按批次、源件／子票类型、资源、文档、页码隔离Object URL与尺寸，合并相同在途请求；
清除缓存后迟到响应不能创建旧URL。只有换批次、新建批次及组件销毁释放缓存，不改变后端no-store安全策略。
字段／审核轮询保持原逻辑，预览缓存不缓存OCR资格或审核状态。见[实现记录](batch-preview-cache-2026-10-13.md)。

2026-10-13 前端boundaryEditing集中管理边界坐标复制、组与区域编号、删除、预检及提交序列化。
草稿以batch_id／file_id隔离，编辑时锁定原revision；轮询改变版本时保留输入但禁止直接保存。
指针起点绑定批次、文件、页码及pointerId，切换或取消不能把旧拖动写入新文件；提交过滤本地编号。
仍通过原confirmBatchFile调用既有批次Application Service，不变更后端Schema、Workflow或治理事实。
见[编辑修复记录](batch-boundary-editor-2026-10-13.md)。

2026-10-13 InvoiceSegmentationProvider增加类型化不可用边界错误。QwenAdapter只记录白名单结构错误路径及类型，
Service将确定性格式／几何错误保存为needs_review和空候选，不重复请求、不造边界。
旧失败批次人工恢复：Router → InvoiceBatchService → 文档Repository／Storage／本地Processor → BatchRepository；
校验租户、checksum、revision、成员和租约，事务内记录既有revise_source_evidence审计并转人工等待。
没有新表、Entity字段或Workflow节点；失败码与attempt_count保留。见[实施记录](batch-boundary-recovery-2026-10-13.md)。

2026-10-13 批次仍逐票调用既有ExtractionWorkflowService，无新增Workflow节点或业务表。
子票页预览依赖方向为Router → InvoiceBatchService → 租户隔离文档Repository／Storage／本地DocumentProcessor；
核验成员、checksum及页码后渲染，不调用OCR或模型。单票派发异常不阻止后续票派发。
前端共享结果、证据、审核提交、确认快照和租约规则；同步器固定批次代次，拒绝迟到与跨文档响应。
实施及尚未覆盖能力见[多票同步记录](batch-workbench-sync-2026-10-13.md)。

2026-10-13 冲突决定与派生复核登记仍在既有PostgreSQL单事务内：先flush父决定，再登记引用它的任务和更新冲突状态。
没有新增表、字段或迁移；失败整体回滚。Application Service在持久化失败后核对真实状态，只有实际已关闭时返回并发409，
仍open的存储失败返回503，不把外键或依赖失败伪装成过期。见[事务修复记录](conflict-decision-transaction-2026-10-13.md)。

2026-10-13 冲突提交使用独立30秒前端预算，避免真实来源二次核验超过默认5秒时被中止。
超时不等于决定失败：弹窗保留输入，提示先核对最新状态；不自动重发，既有相同写请求幂等键复用保持不变。
本轮仅调整前端请求与反馈，不修改Router、Service、治理事实或来源门禁。见[排查记录](conflict-decision-timeout-2026-10-13.md)。

2026-10-13 冲突列表保留旧契约并增加只读evidence_summary；没有新增公开接口、业务表、Entity字段或Workflow节点。
依赖方向为Router → MemoryGovernanceService → 租户隔离的AliasCandidate来源Repository、保存结果Repository与来源校验Service。
Repository读取既有候选来源事实，Service按Run和字段定位案例，仅唯一且文档一致时提供案例入口；不从字段名反造OCR。
治理决定复用既有revision/幂等持久化，并在提交时重新检查受控来源摘要；证据不完整或候选无唯一资格时禁止解决。
同名购方/销货方具备不同上下文时不能全局选择一个字段；关联排序分与字段语义评分分别展示，历史缺失评分分量不补造。
案例索引经现有Application Service重新预检、登记、投影和ready校验；新索引10条indexed、0失败、保持非活动。
43条逐案例结果、旧事实不变证明、部署及限制见[实施记录](conflict-evidence-case-index-2026-10-13.md)。

2026-10-12 准入处理区分completed、awaiting_human_governance和temporary_dependency_failure。
人工等待通过既有complete_claim释放租约并停止调度；可恢复依赖失败保留原有限重试预算。
来源策略升级为source-resolution-v5-traceable-layout及reviewed-source-validation-v5-traceable-layout；
重校验快照为source-revalidation-v3。准入前预检及修订Artifact与正式资格读取隔离，不能授权投影。
依赖方向保持Router → MemoryGovernanceService → 来源重校验/修订Service → 共享结构、比较及Validator → Artifact Port。
普通键值边缘容差受同行、范围、角色、邻字段及唯一性约束；表格仍按行列结构验证。
真实OCR标签与评分片段分别保留，过期OCR比较证据按确定性ID重建，不覆盖历史Run。
部署、案例结果与剩余限制见[实施记录](source-waiting-layout-repair-2026-10-12.md)。

2026-10-12 三Run诊断发现记忆质量Provider禁用时，Policy等待advisory而Worker继续pending重试，
最终隔离；需区分人工治理等待与暂时依赖失败，不能靠启用模型或自动批准掩盖等待分类缺口。
来源标签加工、实际OCR引用及多源比较状态仍存在契约衔接问题，本轮仅诊断，未实现新的放行规则。
详见[三Run诊断](redeployed-runs-diagnosis-2026-10-12.md)。

2026-10-12：Docker构建先以Python标准库tomllib读取pyproject.toml，安装构建工具和运行依赖；
随后复制src并以`--no-index --no-build-isolation --no-deps`安装项目，`pip check`校验声明依赖一致性。
迁移文件和入口脚本复制在项目安装之后，其修改也不触发运行依赖下载。继续使用既有pip缓存和包源，
不新增依赖清单，不改变业务依赖方向。首次构建及依赖声明变化仍需要联网；未自动部署服务。

2026-10-10：来源解析策略升级为`source-resolution-v4-effective-claims`，来源校验策略为
`reviewed-source-validation-v4-effective-claims`。未accepted的候选不冒充有效取值主张；
独立主张、同值异框和真实冲突继续阻断。展示路径来自唯一已保存semantic_context，不从字段名补造。
独立值更正依赖方向为Router → MemoryGovernanceService → SourceEvidenceRevisionService →
MemoryAdmissionService → MemoryRecoveryRepository／ReviewedExampleGenerationService。
受控Artifact绑定原案例、操作者、Schema及来源快照；审核事实事务锁定并复核原准入、Run、原件和快照。
只生成新的HumanCorrection、CorrectionEvent、Recovery和待准入案例，不恢复Workflow、不改write-once结果。
0064仅扩展审计动作约束，不增加表或业务字段。新值、可选OCR引用和来源资格互不等同；
已有准入不会授权更正案例。代码尚待部署，目录合并及正式验收仍通过现有独立发布流程执行。
详见[实施记录](semantic-value-revision-2026-10-10.md)。

结构来源策略 `source-resolution-v3-structural-claims` 与来源校验策略
`reviewed-source-validation-v3-structural-claims` 区分搜索候选、标签观察及独立取值主张。
仅同文档、页、来源范围、标签框、值框和规范化值的完整重复主张可合并，保留全部引用；
同值异框及多主张未决。冲突追溯保存脱敏值摘要及来源引用，无完整依据继续阻断但不宣称真实冲突。
结构校验复用current_layout的键值及table_column能力，已验证表格不用单图固定像素门禁；
结构未知仍不放行。跨字段共享框按实际选中主张核验，排除未选搜索候选。
新别名候选策略field-alias-learning-v2-structural-anchors只使用可验证的结构锚点；
旧批准上下文不可改写，FieldAliasLearningService可创建独立pending上下文修订。批准后合并
仅依据绑定原批准来源的候选ID替代旧条件，并将全部来源和决定纳入不可变清单，冲突不自动覆盖。
SourceEvidenceRevisionService经DocumentArtifactService写独立资格对象，详情只读；
重校验幂等重放沿用已存治理审计Trace，并继续严格核验资源、操作者及版本。
旧资格与封存索引仅兼容读取，不授权新策略模式检索或apply。无新公开接口、Entity字段、表或Workflow节点。
实现及26条复核结果见[结构来源实施记录](structural-source-qualification-2026-10-09.md)。

来源重校验增加服务端内部待发布回放能力，组合根注入语义索引实际摘要验证器；固定目录和
投影摘要不一致时拒绝。预检对象与正式活动版本对象分离，不能通过普通load授予模式资格。
审核结果缺原始OCR时读取受控Artifact，锁定观察及引用checksum；不调用新OCR。
策略摘要将集合规范化后计算，避免跨进程集合顺序导致重校验记录无法读取；每次写入仍锁定来源快照。
准入详情publication_status只用于展示批准未发布的标签及上下文状态，观察展示不改变绑定。
目录准确性验证按可信catalog绑定跳过案例检索，保留语义评分、当前证据与最终Validator；
目录和语义索引通过既有事务发布，不自动激活案例索引或恢复apply。
目录准确性记录使用catalog-accuracy-v3-final-result契约：baseline与write-once最终结果必需，
suggestion仅在真实执行并保存时纳入。最终结果绑定不可变Run快照及原件checksum；读取放行记录时
重新核验所有证据摘要。旧目录记录兼容读取，记忆启用仍使用原三阶段契约。
来源详情与模式来源共用批准别名上下文检查。上下文未满足明确报告治理阻断，不引导用户通过
重新框选绕过约束；字段评分通过与模式资格分开显示。
新版完整机器关联独立通过门禁时，来源解析不再让旧目录人工修订遮住它；旧修订只读保留，
不继承新版目录资格。历史datetime经年月日解析后仍保存原表示，日期变化和新造值拒绝。
实施记录见[批准别名发布记录](approved-alias-publication-2026-10-09.md)。

已批准案例的来源重校验由MemoryGovernanceService调用SourceRevalidationService，复用绑定评分、
多源比较与Validator，经DocumentArtifactService保存独立对象；Router不访问数据库或模型SDK。
请求只能提交准入revision、原件checksum及来源快照，租户/操作者/有效目录/索引/策略由服务端绑定。
本地语义Provider计算检索和重排，标签模型预算为0；不调用Vision/OCR或付费远程模型。
详情、模式预检及来源修订读取同一有效重校验证据。原业务值与Run保持不变，真实冲突保留。
目录/索引/原始证据/准入revision变化时旧对象不再授予资格；不自动发布目录或切换apply。

来源修订审计操作 `revise_source_evidence` 由迁移0063同步到数据库CHECK约束及ORM；
对象保存与审计存在独立持久化边界，审计失败时保留对象，按原提交幂等恢复审计和请求完成状态。
降级迁移在存在修订审计时拒绝执行，不删除历史治理事实。

来源修订可行性返回逐观察的 `revision_value_references`，仅包含实际通过来源校验的受控OCR引用。
前端据此过滤值框，标签框独立展示；提交仍由Application重新校验。结构阻断使用安全原因白名单
提示，不映射为revision过期，不回显未知错误正文。金额规范化与结构资格保持独立。

来源资格闭环使用同一保存观察选择器，并优先定位不可变人工修订引用。API观察契约类型化；
修订可行性独立于模式资格，多个可靠观察不再因数量超过一条关闭入口。新版来源修订v2绑定
受控保存证据checksum、准入revision、原件checksum、验证目录及策略，旧v1只兼容读取。
人工确认可从真实OCR重算结构候选，但不能从审核值反造框位；再次读取必须复验真实引用。
自动来源由组合根注入既有Codec与Validator，复核原始绑定、唯一关联和最终字段路由；
缺少完整审核来源快照、最终门禁或Validator依赖时关闭模式资格，不沿用旧快捷放行。
搜索候选不作为跨字段共享框主张，accepted的独立取值竞争和真实冲突仍阻断。
新索引manifest额外锁定来源校验策略；旧sealed manifest与投影不改写。
Application依赖既有Port和Service，Router仅转发契约，Entity、Workflow与数据库表均不变。
实施及当前22条来源结果见[来源资格闭环记录](source-qualification-closure-2026-10-09.md)。

Qwen故障分类只读取固定异常类别和有界cause链，不保存异常正文、请求或远端响应体。
诊断包读取当前受控JSONL保留attempt/latency并提供恢复建议，兼容旧日志，无诊断远端请求。
熔断拦截记录request_sent=false，不能按attempt_number把未发送请求计入实际发送次数。
工作台复用现有failed/failure_message显示恢复提示，无新API、Entity、Workflow节点或表；
最多3次发送、持久预算及恢复机制保持，不自动重新提取。诊断不能证明远端根因或服务恢复。

准入详情Presenter使用SourceEvidenceSummaryResponse校验来源摘要，再以JSON模式序列化
嵌入现有详情响应，确保内部tuple原因码输出为数组。Application仍保留不可变tuple；
不以关闭响应校验或删除诊断字段修复500。无来源摘要的旧详情契约兼容。

来源诊断补修使用 source_evidence_resolution 统一详情、修订及投影预检的来源解析：
唯一目标取值观察优先于无独立取值的重复标签，但多个取值主张（含同值异框）继续阻断。
只有搜索候选、没有选中目标字段时明确返回 target_binding_missing，不任选观察制造关联。
主体值比较复用既有 name-punctuation-v1；日期和金额复用既有类型归一化，编号严格比较。
固定批准标签可与保存的完整语义路径精确核验；要求全部路径组件已验证、末端标签框一致、
值框来源范围一致，不能仅靠父标题或单个“名称”赋予模式资格。负向标签约束保持。
来源响应新增可选 diagnostics，原原因码/状态兼容；前端区分封存时预检与当前逐观察诊断。
索引报告通过现有读取接口定位对应准入详情，不增加公开API、Entity字段或数据库表。
来源被阻断时，SourceEvidenceSummary 仍返回保存的 observations 和 revision_options，
因此“没有唯一主来源”和“没有保存观察”可以区分。人工修订请求可引用目标字段、标签框和值框，
但服务端只接受同一 Run 的受控 OCR 和已有目标候选；修订 Artifact 不覆盖审核事实，也不直接赋予模式资格。
自动确定性绑定也经过 ReviewedSourceValidationService，并保存来源资格引用；
只有 `association_verified`、唯一值框、批准标签、当前值校验和全部结构/冲突门禁同时通过时，
才使用 `automatic_deterministic_binding`，不再强制要求 `human_association_confirmed`。
2026-10-09 部署复核仍为1条eligible/21条blocked；没有新增合格来源时不创建重复或缩减成员的v3。
本轮19条仍3合格/16阻断，无新增合格来源，v3未创建；v1/v2保持，正式有效shadow。
部署、治理清单及验证见[排除案例修复记录](source-case-diagnostics-2026-10-09.md)。

2026-10-09 来源证据修订由 MemoryGovernanceService 调用独立来源证据服务，
通过已有 Repository/Artifact Port 读取可信租户案例、原 Run、审核及准入 revision。
API 不访问数据库或模型；服务校验原件 checksum、保存 OCR 引用、审核值及唯一结构关联，
以不可变 Artifact 保存人工来源确认，不覆盖 ReviewedExample、审核事件或原 Run。
修订派生人工确认视图保留机器评分及机器验证标志，随后仍执行共享框、角色、范围、
竞争和目录硬门禁。日期/金额比较使用既有规范化，编号不丢失前导零。

案例索引构建先锁定 manifest，再保存带来源 checksum/revision 的不可变预检报告，
仅 eligible 成员登记投影；其他成员明确排除，不创建注定失败的投影记录。
投影前再次验证来源 fingerprint、准入 revision 和模式 checksum；封存 ready 时复核
成员集合、indexed 状态和报告 checksum，读取时继续验证这些绑定。
sealed 索引恢复只复核，不重新登记成员；新增修订或成员需要新的非活动版本。
旧无预检报告索引保留原读取契约，旧失败记录不自动重试。

准入页面将治理批准与模式资格独立展示，仅 needs_source_revision 提供确认入口；
blocked 保留原因。原图读取不触发 OCR，未证明坐标映射时不叠加猜测框位。
本轮 batch5-v2 为非活动 ready（3 indexed、16 excluded、0 failed），正式有效 shadow；
未完成新索引正式租户验收，不授权 apply。详见
[来源证据实施记录](source-evidence-projection-2026-10-09.md)。

移除Workflow在字段Validator之后施加的任意pending标签整单否决；不改变节点或主要顺序。
本次仅nodes.py补修已部署至API及提取Worker，复用本地应用镜像，无远程提取或模型调用。
可选标签保留为证据，最终路由继承字段Validator。旧pending仅有提交错误的状态不得自动批准，
需按当前证据受控重新校验，不构造空HumanCorrection绕过明确审核契约。

工作台按原始规则与原因合并文档级重复提示并保留展示次数，提交错误与文档校验提示区分。
合并仅为前端展示，原审核请求和历史事实不变，不据此清除实际冲突。

共用审核提交器以corrected_invoice或当前invoice为最终业务值来源，可选框只提交保存引用。
空值选择任何类型的框均在前端拒绝；普通字符串框值必须等于最终审核值，日期与金额由后端解析。
取消框关联仅移除手工引用，不修改字段决定、当前证据、Validator或记忆资格。

工作台及批量审核将可选标签观察默认折叠，与实际业务值审核分离；仅改变展示，
不删除来源、不改变Validator或后端审核请求。定位标签输入错误时先展开祖先details。

当前OCR主体路径仅包含容器内部且角色一致的标题，区域结束边界引用用于防跨区而非路径拼接。
上述后端补修通过60项定向回归但尚未部署；Docker构建元数据等待已停止，未切换服务。
明确银行账号和税号标签复用非目标标签策略；模糊“其他”不按标签单独否定。
原始标签与18字段归属选择分开展示，缺少可验证结构时不补造上下文。

审核页面仅本地化固定技术原因，不改字段路径或业务值；null与缺失显示分离。
空值已确认状态依据human_correction证据及human_confirmed信号，不由null单独推定。
工作台及批量审核共用提交校验，拒绝null到null的修正和空值手工OCR引用；后端硬门禁保持。

人工审核默认租约与最大租约均为3600秒，领取及同账号继续审核使用同一服务配置。
配置调整不回写已签发租约；旧租约到期后重新领取，revision和提交快照校验保持不变。

精确标签统一进入真实语义检索、重排和既有综合评分；降级候选仅保留待审。
日期精确标签是必要条件而非审批状态。当前模型复核复用合并批次，选择真实候选后
重新绑定和执行Validator，不赋予模型建议独立分数。绑定策略为
field-semantic-binding-v4-scored-labels，准确性发布策略为accuracy-publication-v5-scored-labels；
旧记录不跨策略放行。新shadow准确性及模式排序应用验收通过后，已恢复demo-tenant有效apply；
旧启用后Run保留远程Vision三次网络失败事实，不恢复或重置预算；用户重新授权后，
新Run run_70264be954d040f5a2a50212887e7c17完成同原件后置复核，17通过/1待审、
通过值错误0，正式有效apply及放行valid。普通流程基础已通过字段不重复应用模式，
本次模式排序及评分应用均为0，不将本次基础通过算作新增记忆收益。
正式记忆验收配置在Run创建前核验非空、唯一且属于Schema的目标字段；
目录独立验收不与记忆验收混用。无新Entity字段、表或Workflow节点。

Schema5 案例转换先核验独立新版准入、原版准入及受控转换快照。
`CurrentEvidencePatternSource` 对原关联已由机器验证的来源继续执行既有机器模式规则；
只有原关联未验证时才调用独立审核来源验证器。转换本身不等于人工框位确认，
也不将机器来源强制改成人工选框来源。目录资格、当前结构、共享框及冲突约束不变。
发布准备失败保留待验证目标 ID；不会把不合格来源投影或自动批准准入。
目录发布统一读取准确性验收记录。除 ready 合并目录外，已批准的单目录也可发布；
Service 核验目录治理资格，Repository 在同一事务内复核有效目录、批准标签、未决合并与
pending 标签，再同时激活目录及语义索引。派生存储别名切换失败沿用补偿路径。
正式 apply 放行引用已更新为 Schema5 受控记录；其他租户配置保持不变。

Gold提交的Schema5两日期接受YYYY-MM-DD及YYYY/MM/DD，核验真实日期后保存YYYY-MM-DD；
输入副本归一化，框内原文和历史对象不改。历史Schema4入账保持原有语义。
Application捕获Pydantic类型错误时仅返回固定字段路径与原因码，不返回输入或异常正文；
前端用字段及原因白名单生成提示，未知诊断继续使用通用错误。Entity及冻结门禁不变。

准入详情的approval_policy_version由Application Service当前批准策略提供，
与记录历史policy_version分开。页面只接受当前策略的最新确定性评估，
按评估时间和ID排序，与后端一致；仅模型建议、策略不匹配和硬失败不能放行。

Schema5上线准备通过Application Service编排来源复核、受控schema-copy-v1快照、
独立pending准入及pending标签，不把Schema4批准迁移为新版批准。
Repository在同事务校验标签来源租户、Schema、目录有效性和语义，版本建议不产生人工映射。
Gold新版本保存独立原件副本，复用当前checksum核验及已有框位；只生成open标注。
Gold列表支持尚无提取Run的已登记草稿，run_id为null，不伪造执行记录。
现有example_schema_migrations及Artifact/StoredObject承载转换，无新增数据库表。
非活动18字段基础索引已核验实际投影；正式提取、目录发布和apply放行仍等待新版治理。
详见[准备记录与操作清单](schema5-publication-preparation-2026-10-08.md)。

2026-10-08当前策略`accuracy-publication-v4-calendar-day`，Schema为`5.0.0`。
Domain统一解析日期，Entity的两个日期字段均为`date | None`；入账字段名保持不变。
Vision归一化、OCR比较、最终Validator、模式来源复核及审核输入只比较当前年月日，
忽略钟表时间和时区偏移，不进行时区换日。日期精确标签、来源及冲突门禁不变。
Repository继续持久化JSON日期字符串，无需数据库DDL；API使用独立历史响应类型保留旧时间。
基础语义目录版本为`field-semantics-base-v5`，旧Schema4索引不能直接提供新版支持。
策略及Schema变化不自动迁移旧记忆验收，正式有效shadow，来源和双索引须重新验收。
见[日期存储记录](calendar-day-storage-2026-10-08.md)。以下为历史阶段记录。

2026-10-08策略accuracy-publication-v3-amount-renderings：当前真实金额表达行允许大写标签和值同框，
以同来源/页/行、唯一小写限定词和等价Decimal证明关联，不能仅凭限定词相同或模型意见放行。
Vision对三个金额字段解析语言表达并保留原文；可选amount_renderings进入现有合并复核批次，
不增加Workflow节点或模型批次。旧记录不原地更新，新策略正式记忆保持有效shadow。
入账datetime仍要求当前明确时分，不把准确日期当作完整时刻。新实际Run17通过/1待审，
大小写等价的可追溯证明来自保存OCR；本次Vision未保留逐表达归一化响应，不将正确数字输出
宣称为跨语言模型逐项复核验收。见[补修记录](amount-renderings-2026-10-08.md)。

2026-10-08运行策略accuracy-publication-v2-current-evidence-review：先确定性汇总当前来源，
完整OCR绑定参与首次比较；未决字段使用一次合并批次获得当前选择与可选案例匹配建议。
当前选择与案例应用独立记录，模型不提供审批或新分数；最终仍由现有关联和Validator裁定。
阶段Artifact保存runtime_versions及完整suggestion，恢复校验后复用，损坏不重新识别。
策略变化使旧记忆放行记录失效，当前有效shadow；发布记录不自动迁移到新策略。
实际新Run14通过/4待审，采集方式/发票号已通过；大小写金额路径不能仅凭同页标签互证。
临时正式验收版本配置已移除，未签发新策略记忆放行记录，普通提取只复核真实待审字段。
入口、技术契约及验收见[current-evidence-review](current-evidence-review-2026-10-08.md)。
以下为保留的历史阶段机制。

通用发布记录策略accuracy-publication-v2-order-or-score：HTTP激活请求的acceptance_reference由
MemoryGovernanceService交给AccuracyPublicationService读取受控Artifact，核验租户、
Schema/运行策略、18字段语义索引、实际验证Run及Gold证据。目录记录与记忆记录独立；
旧evaluation_run_id兼容读取但不能替代准确性记录。记忆记录还核验封存案例索引摘要、
明确审核和准入revision、当前来源模式摘要及实际排序或评分应用。启用读取要求活动双索引相符。
正式验证固定版本配置仅在服务端，未把正式租户加入隔离白名单；普通业务无有效放行记录
保持shadow。索引Worker共享受控证据存储，PostgreSQL来源事实与Milvus投影摘要必须一致。
demo-tenant已完成自身准确性发布与记忆启用验收，当前有效apply；旧阶段限制说明保留为历史记录。
普通增强先从受控baseline恢复完整OCR，再计算真实待审字段与合格案例的交集；
已通过字段不为匹配而转为待审。验收可显式指定目标字段，单独记录基础通过与模式应用。

v4当前关联互证：field_association_contract统一已验证候选资格；模式重算接受后，
multi_source_ocr_comparison仅同步精确来源观察并清除对应生成异常。
无值/框的标签观察须由同文档页唯一当前OCR来源互证才消除旧评分不确定性，
Provider异常、真实竞争、类型和结构冲突保持。最终Validator仍决定字段路由。
隔离实际DN/CN闭环已通过；正式来源上下文与索引前置检查阻断，仍shadow。
正式证据扩展、摘要绑定受控验收及自动回退尚未实现，见
[闭环记录](dncn-memory-closure-2026-10-07.md)。不迁移隔离来源或记录。

v5固定隔离字段绑定锁定独立Field Semantic Index，核验其18字段覆盖、目录/Schema及实际
Milvus投影摘要，不读取目录不一致的旧活动索引。正常与固定流程共用检索、rerank及评分。
非日期的非字面语义须有实际召回和当前独立关联，日期仍要求准确Schema标签或批准日期别名。
索引缺失或摘要变化在发送前阻断；案例索引另行封存。模式支持只参与现有分量，权重和门禁不变。
GraphState不保存原始OCR，隔离记忆阶段从同Run受控baseline对象恢复当前来源范围；
Artifact读取核验租户、文档、大小、有效期及checksum，服务层核验Run及完整版本快照。
来源范围缺失继续阻断，不能因为历史来源合格而忽略当前来源。运行策略变化禁止恢复旧Run。
旧实际结果与新策略离线回放分别记录，回放不产生业务写入或远程模型发送。

IsolatedExtractionBindingService仅允许memory_pattern_validation_tenants中的服务端固定配置。
创建Run前校验清单及封存摘要，使用现有StoredObject保存run/document/checksum及版本快照；
摘要纳入队列幂等指纹。Worker在发送前读取该快照，配置移除或变化均拒绝，确定性失败不重试。
ContextVar仅在可信Worker执行范围绑定，字段目录和检索共享固定版本；GraphState保存版本摘要
与阶段对象引用，恢复不得切换活动目录或索引。baseline与memory阶段保存在受控派生存储，
不保存完整内容到日志。业务18字段、节点顺序及数据库表均不变。

PatternIndexManifestService由bootstrap单次组装，复用DocumentArtifactService、目录服务、
IndexProjectionRepository和现有IndexIntegrityVerifier。Application服务依赖Port，不新增表或API。
定义清单绑定可信租户、索引、父文档、Schema、批准目录及策略摘要；投影完整性另以不可变封存
对象锁定。原案例catalog_version保留；FieldPattern.validation_catalog_version只表示来源资格复核
使用的目录。投影、检索重建来源及模型前引用复核传同一index_version；读取失败、目录失效或
摘要变化阻断。无清单的旧索引沿用旧规则。技术引用同步到State、API和两处审核展示。
隔离同图验证与正式租户apply验收仍分别治理；新目录命中不等于案例模式收益。

审核来源资格与原机器关联分别记录。ReviewedSourceValidationService由bootstrap单次组装，
投影和检索共用；通过Repository读取可信租户的分阶段审核快照和有效准入，通过Artifact
读取审核前已登记、完整性及保留期通过的OCR，在current_layout重算行列或角色支持。
原association_verified和已完成结果均不修改。未知标签、缺框、竞争、类型异常和多源冲突
仍阻断。reviewed_source_validation_v1以不可变摘要身份登记到现有StoredObject事实表；
模式来源引用包含裁决checksum，使新投影内容与策略可追溯，不修改旧锁定索引。
检索时重新核验来源与准入，不将历史裁决对象自身当作永久放行凭证。实施见
docs/reviewed-source-validation-2026-10-07.md。

同图模式复用由 Workflow 传入可信 current_run_id；检索 Port 的来源查询及批量匹配
服务分别复核准入与时间先后。无当前 Run 时保持评估来源排除。同文档去重不等于同 Run，
历史值及绝对坐标不进入模式。memory_pattern_mode 独立于 targeted_reread_mode：仅隔离
验证租户允许验证 apply；正式应用须加载租户受控、完整性验证的功能验收派生对象，核对
模型、Prompt、Schema、目录及活动索引版本。对象缺失或不一致降为 shadow。

API 和 Extraction Worker 从 bootstrap 获取同一配置；StoredObject Repository 与
FileStorage 保存验收对象，不新增业务 Entity 或数据库表。前端共享提交确认组件不推断
字段归属；快照核对文档、Run、任务 revision、租约及 correction，取消不发审核请求。
自动结果只读，未操作字段不会成为人工确认；技术标签映射与框位审核仍独立治理。

分阶段审核的记忆恢复等待业务结果，等待不是远程失败：Worker区分未终态等待与终态
缺结果；后者继续有限重试。结果登记后Application Service通过独立Repository事务唤醒
仅因extraction_result_not_ready休眠、无活动租约且同租户同Run的记录，保持历史attempt_count。
不修改审核事实事务、结果write-once或模型发送预算；恢复失败不改变已完成业务结果。

金额表达行的标签解析和父片段抽取兼容限定词中的OCR空白，片段引用仍使用原文偏移。
父片段无法解析时，子限定词不能标成已验证；恢复策略为explicit-rendering-row-v2-ocr-whitespace。
该转换仅针对已识别标签，不转换编号大小写或主体业务文本。

只读预检分别报告批准案例、可生成来源模式、评估来源排除及未批准数量；Gold契约
验证与原件内容裁决分开。保存证据上的Mock排序/评分应用不等于真实模型支持或资格
改善，不能据此启动正式验收。已批准别名的必需锚点仍由治理版本管理，模式不覆盖。

current_layout.amount_rendering_row验证同来源同行的明确金额父标签、独立大写金额、
小写限定词及数字框，并检查两种金额等价。key_value_row、table_column、amount_column及
compose_semantic_context复用该判断，不把汇总表达行作为新列头。来源组件保留真实引用；
数字路径引用父标签文本片段及小写框，不把大写限定词赋给数字，也不推算缺值。
重复小写框、多数值或表达异值返回未确定结构；explicit-rendering-row-v1纳入恢复指纹。

当前OCR绑定的候选路径保留排名可见字段与当前标签/结构支持字段的并集，避免result_limit
丢弃局部角色候选。决定状态、分数及接受门禁保持原样；模式仅可对保留候选继续复核。
current-label-candidates-v1纳入评估恢复指纹，不静默复用旧策略基线。
诊断--rebind仅对保存原始OCR执行本地绑定，标签远程匹配预算为0，不写回运行事实。

保存结构诊断在缺审核恢复快照时使用只读检查点入口；只解析具备原始OCR必要字段的
受控对象，跳过旧结构化观察并统计原因。选取有界最新对象，核验大小、有效期及checksum，
输出框引用和结构状态，不输出业务值、不执行识别或节点。该诊断不改变历史运行或评估结果。

批量模式Prompt显式要求顶层matches对象及限定字段/枚举，不将根数组、字符串、null或
未知键转换为有效响应；确定性校验错误不重试。explicit-object-envelope-v1纳入恢复策略摘要，
旧Run不重写。诊断包保留白名单错误根部/路径摘要，完整响应及input仍不输出。

Provider响应校验错误的failure_stage及validation_errors由JsonFormatter显式白名单保留，
最多8项、每路径8段，仅保留契约字段名、有限索引及已知错误类型，不保存input/msg/原文。
只读检查点诊断同时查询可信租户/run范围的有界ModelCallEvent技术审计；
预算reserved与实际vision/matching发送分别报告，不将诊断Run混入正式收益统计。

FieldPatternMatchingService通过bootstrap注入FieldSemanticCatalog.is_approved_pattern_label。
历史标签与当前标签不同时，以当前binding_decision的Schema及catalog_version精确读取目录，
核验Schema显示名/字段路径或批准正向别名，负向标签优先阻断，不使用活动版本回退。
模型仍须返回有效支持引用、equivalent关系及匹配局部拓扑；角色、范围、竞争和多源冲突
继续由当前证据验证。成功变体记录field_pattern.approved_label_variant，仅参与排序，
资格由原requalify流程复核。缺验证器保持旧行为；版本v4-approved-variants纳入恢复指纹。

current_layout为纵向标签/值表验证显式列角色、非重叠列范围和至少两条独立对齐行。
绑定与semantic_context共用同行目标值列交点，中间元数据保留结构引用而不作为值。
已识别列角色但缺结构或值时返回空候选阻断标记，不退回最近框；重复值列头同样阻断。
结构区分策略verified-label-value-columns-v3纳入恢复指纹，旧结果不追改。
独立诊断可显式复用受控原始OCR对象，校验原件、视觉快照及来源；只重算当前关联，
不把跨策略原始观察复用解释为正式基线恢复或收益。主体Gold差异保留人工裁决。

scripts/evaluation_checkpoint_snapshot.py复用租户范围Repository与Workflow get_state，
PostgreSQL连接设置default_transaction_read_only，不执行checkpointer.setup或节点调用。
检查点身份及来源校验后拒绝human_correction输入，受控内容不打印；仅用于独立诊断，
不能替代正式评估的同次基线或恢复兼容检查。业务Entity、Workflow及数据库表不变。

多源比较在字段绑定未决时仍检查已接受OCR与Vision值：真实异值保留CONFLICTING及
来源引用，同时保留field_binding_unresolved，不因一致值解除归属门禁；未接受OCR不
作为冲突证明。该版本accepted-source-conflict-v1进入评估恢复指纹，旧对象及结果不改写。

独立诊断脚本可按checksum比对原运行文档与冻结Gold文档，保留各自ID和来源，不改写事实。
审核前恢复快照可能含旧结构化OCR；第二样本诊断显式分离Vision输入，再使用受控快照中的
当前原始OCR重绑，避免混合两套观察制造竞争。诊断对象独立保存并校验来源、策略及checksum；
Mock模式应用不冒充真实Provider支持或正式收益。细节见安全降审执行记录。

当前入账时间使用Domain temporal.parse_current_datetime验证完整时间；OCR日期候选仍
保留，但类型为date且不能作为datetime印证，日期与完整时间不再共用截断比较。
current_layout.key_value_row以同范围的连续显式键值行及左右对齐值列验证行归属；
关联服务复用其候选和区域引用，不调整距离、评分或门禁。多值仍竞争，跨范围不借证据。
时间门禁与键值行策略纳入恢复指纹，旧结果不回写。
Application在当前明细网格及列范围均已验证、没有合计或未确定汇总标记时，将明细
列头记录为field_binding.current_detail_column_without_total的IGNORED技术决定；
保留框及来源，不生成业务总额、别名或有效模式。Domain仅增加此明确局部排除原因，
序列化保留决定；多总计、结构不足和类型错误仍待审，旧记录不追改。

模式匹配在Application层优先无真实冲突的待审完整字段组，有界选择12条模式及24组候选；不截断字段内
负例或竞争组，未入选组维持原状态。当前来源、共享框和冲突检查仍使用全部基线证据。
已验证且没有新冲突的接受决定不因正向先验重新计算而降级；其引用不计新增评分应用。
连续键值行证据在current_layout区分表单与列头，绑定及展示复用同一结构。
输入选择、资格复核及结构区分版本均纳入恢复指纹；Schema及Workflow保持不变。
竞争复核区分field_pattern.input_groups_bounded技术提示与实际关联失败；无OCR候选的
视觉证据保持原记录，不以OCR字段归属检查制造新失败。其他竞争及归属错误仍阻断。

2026-10-07隔离预检复用既有投影及完整性服务：生产激活校验要求完整批准案例覆盖，
隔离评估使用verified_example_digest核对选定投影与Milvus清单并锁定摘要，二者不能混用。
新增只读预检和覆盖诊断脚本不调用Vision或模式匹配Provider，不修补历史检查点；
保存证据策略不兼容、范围缺失时仅报告诊断缺口。实际进度见
[安全降审执行记录](safe-review-goal-2026-10-07.md)。

审核结构上下文使用技术契约ReviewOCRBox：保存当前source_scope、引用、文字、框位、
锚点类型与结构验证状态。每条绑定最多256个范围内OCR框和24个结构锚点，未知上下文
默认未验证。当前OCR关联服务提供这些证据，共享Codec/State/API投影；业务Entity不变。
审核展示共用角色/金额父标签规则，不修改observed_label，也不根据用户下拉选择反造标题。
人工提交selected_ocr_reference与旧selected_association_index互斥，只能引用保存范围内的框。
关联Service复核审核值、角色冲突和共享框；非已验证候选的补选单独记录人工来源且
association_verified=false。映射确认与框验证独立，缺框可审核文字但不能生成有效模式。
旧记录的可选框仅来自已有association_candidates，不重读、不更新已完成结果。
人工选框引用在PostgreSQL审核事实及Workflow恢复中完整保留；模式来源拒绝human_correction
代替原视觉证据。批量模型结构错误诊断只记录有界白名单路径及错误类型，不记录值或响应。
单图预览仅在当前页尺寸一致时高亮；无法确认坐标映射时显示框位，批量页沿用裁剪映射。

人工审核按ReviewRequest中的字段及绑定执行，不扩展18字段、不要求全页确认。无可操作字段及绑定时展示空状态并禁用提交。shadow增强失败保留field_pattern.shadow_matching_unavailable技术提示，Validator仅从业务评分与路由中排除此无字段提示；字段级异常、其他全局异常、apply失败及严格评估失败保持原门禁。旧审核事实和长期准入状态不改写。

批量模式匹配的当前文档门禁按可信租户读取DocumentReference，比较document_id、storage_uri、mime_type与checksum，并要求available及未过期。GraphState不保存size_bytes和保留期，因此不得用整对象相等性拒绝有效检查点；对象存储附加元数据仍由数据库管理。来源引用及当前证据门禁不变，在线shadow增强异常仅作技术提示并沿用基线路由，正式评估异常仍阻断。

下一轮规划见 [隔离评估恢复计划](superpowers/plans/2026-10-06-isolated-evaluation-recovery-plan.md)：
成功基线阶段恢复已实现：DocumentArtifactService通过StoredObjectRepository按租户和
确定性对象ID查找available记录，再由FileStorage验证元数据、大小及checksum，Codec恢复结果。
基线绑定原件、Job、模型、Prompt、Schema、预处理及策略；保留原耗时，不使用缓存读取耗时。
正式Worker要求隔离v2及摘要，Batch在模型调用前核验全部Gold与锁定内容；
检索失败恢复复用基线。成功发送至完成存储之间的崩溃窗口仍计入原预算，不能保证绝无重复发送。
未增加数据库表或修改业务Entity；线上保持shadow。
检查点持久化显式接收有界模式排序/评分计数及对应阶段原因；非法计数仍阻断。
Batch将检查点格式错误转换为EvaluationCheckpointError，Worker非重试隔离并记录
evaluation.checkpoint_invalid，避免将持久化契约错误误报为Gold错误。
离线诊断入口由bootstrap组装EvaluationEvidenceDiagnostics，依赖Artifact Service、Codec及
Validator Ports，不依赖Vision、OCR或模型匹配Provider。Artifact统一读取baseline/result，
核验租户、确定性Job/文档对象身份、生命周期、元数据及checksum；诊断再核验版本和策略。
CLI通过现有Repository只读核验批准来源并比较前后发送审计；输出独立诊断文件，不写正式结果。
模型ID在候选排序后不能当作数组下标；保存引用不足时明确标记映射缺口，不补造原始模型建议。
受控评估对象使用evaluation_extraction_payload在通用Codec输出之外补充原始OCR；
通用Codec仍不保存原始OCR，避免进入GraphState。旧基线缺OCR观察时停止正式恢复，
离线诊断标记source_scope_evidence_missing，不将缺失误报为来源范围不符。

2026-10-06 隔离模式增量：API → EvaluationJobService → MemoryBenefitBatch/Evaluation
→ 检索/完整性 Ports ← PostgreSQL/Milvus Adapter。技术任务保存索引内容摘要，
政策指纹进入幂等及恢复校验；指定版本的检索不读取活动索引作为回退。
完整性验证允许批准案例的隔离子集，生产激活仍要求完整原事实清单，不放宽。
PostgreSQL按文档及checksum解析排除案例ID，Milvus在top-k之前过滤；匹配阶段再次复核。
VisionExtraction共享批量匹配及OCR资格重算；已核实模式只贡献既有检索分量，
当前目录、类型、局部位置、角色及多源门禁保持独立。shadow只投影建议元数据，
不修改业务值、接受状态或实际比较。新增评估表锁字段不进入Entity或Checkpointer。
隔离注册支持不自动排队全部案例，仅显式核验来源的案例进入隔离投影；默认重建行为保留。
API已补齐索引版本透传。Milvus在相同过滤条件下先检索dense，空集不发送融合请求。
本地部署及隔离v2完整性核验已完成；唯一新增评估因部署前接口遗漏绑定活动索引，
继而遇到空融合异常，已隔离。无完整严格验收指标，不能宣称产生降审收益。

2026-10-06 采集方式：Domain collection_methods.py 提供有界联合语义判定，
Application字段绑定将当前唯一框、无角色及负向上下文冲突的明确递交/上传语义用于
现有上下文分量，相对位置分量保留原几何计算。精确标签分量保持真实，不生成已批准别名或历史真实值。
明确采购业务值同时阻断检索评分和精确目录回退；未知值中性，阈值及全字段门禁不变。
评估检查点/摘要记录collection-local-semantics-v1，不复用旧策略检查点。
用户确认字段表示图片内容，而非本次网页/API上传渠道；未修改Entity或事实事务。
184项相关测试通过，已部署并核实shadow与原几何评分；API/Worker/OCR健康，GPU复用。
7条批准案例中6条已indexed且非评估模式来源可验证，1条凭证号投影失败，未进行最终配对验收。

2026-10-06 路由配置：用户选择 `memory_targeted_reread_mode=shadow`，已重启并核实
API与提取Worker；符合资格的重读建议不应用到业务值，apply仍未开启，证据门禁不变。
18项路由/预算/基线复用Mock测试通过。用户恢复正常认证页面后补采两份不同checksum
信息单，各一次Vision请求，均待审；未创建最终配对任务，业务审核与准入仍由用户决定。

2026-10-06 日期与表格金额：Domain `amounts.py` 提供严格数值和中文元/角/分解析，
OCR、Vision Adapter、人工修正入站及审核框匹配共用，不改变18字段 Entity。
当前金额的多种表示必须精确相等；勾稽继续沿用现有容差，不能消除表示冲突。
`current_layout.amount_column` 以同源/同页/同子票表头中线限定列，跨列对齐数据作结构支持，
合计行提供纵向关联；重复表头阻断跨表搜索。多个合计候选保留供审核，不自动选最高分。
金额组要求三项独立当前关联、多源印证和原业务规则通过；缺值不生成差额。
日期关联检查要求当前标准名/批准别名的目录命中，日期格式和历史模式不是归属证据。
明确电话、地址标签退出业务绑定但原始框继续用于区域分析；不按值或备注内容过滤。
旧缺框记录不补造，审核页显示缺框状态；原有候选ID、范围和类型校验保留。
新评估检查点及摘要记录 `date-label-table-amount-v1`，不重算旧Run或报告。
本轮285项后端、33项前端测试及构建通过，8个核心模块类型检查通过；已部署本地。
API/Worker健康、OCR可达，GPU容器复用；qwen3.8-27b及自动路由off保持不变。
当前143条批准案例中134条关联未验证、2条模式来源不可验证、7条评估来源排除；
可用非评估模式为0，不启动最终付费评估，不宣称降审或未知版式泛化已验收。

2026-10-06 名称兼容：Domain `value_comparison.py` 提供版本化比较键，只将中文
括号、逗号映射到英文对应符号，不删除标点、不折叠大小写、不改变业务 Entity 原值。
OCR比较、关联验证、已批准模式来源比较及新评估裁决复用同一规则；编号不兼容转换。
新裁决摘要记录名称策略版本，检查点指纹包含该版本；不重写旧裁决或冻结对象。
此比较规则不替代当前角色、唯一框、来源一致、类型与业务门禁。
本次已通过管理脚本部署应用；API/Worker 健康、OCR 可达，GPU 镜像复用。
未新增远程提取或评估，审核事实与长期记忆准入仍独立。

2026-10-06 文档级模式建议：`VisionExtractionService.match_baseline_patterns` →
`FieldPatternMatchingService` → FieldLabelMatching Port ← Qwen Adapter。
Provider 接收最多24个值盲当前组合及12个批准模式，不接收历史真实值、来源坐标或
历史原文。Application 在调用前复核租户文档、PostgreSQL 准入及原运行关联，并排除
当前文档/checksum；调用后验证引用、负例分区、角色、来源范围、共享框和当前冲突。
无反向证据的建议仅改变候选顺序；不改关联验证状态、业务值、评分阈值或接受决定。
技术契约 pattern_matches 同步 State、结果序列化、API及审核展示；旧记录为空。
Qwen 批量匹配与视觉定位共享 `vision-v1/document/batch_location` 的持久发送身份。
评估通过已有 Artifact/FileStorage/StoredObject Ports 保存配对实际基线与派生结果，
基线在匹配调用前保存；报告只保留引用，日志和 Graph 不新增原文。
尚未完成隔离索引固定/内容锁定、全评估集来源排除、模式参与既有评分及资格重算。
线上自动路由继续关闭；这些增量不等于严格降审验收通过。

2026-10-06 裁决修订：API `POST /memory/gold/{document_id}/revisions` →
`MemoryGoldService.draft_revision` → 现有 Document/Gold Ports；仅授权裁决身份可
为同 checksum 的另一个文档复制旧冻结标注并修改指定可见字段，保存为 open 标注。
来源文档与旧 Gold checksum 保存在修订组标识；服务不冻结、不改旧 Gold、不准入记忆。
主体与编号多源比较保留标点、大小写及前导零，仅去除首尾空白；历史宽松匹配不能
证明当前值无损等价。审计脚本只输出技术引用与原因码，不输出字段原值。
最终配对评估仍以有效模式非零为前提；固定隔离索引选择和评分资格重算尚未完成。

2026-10-06 本地启动管理：`Get-ManagedProcess` 先核对 PID 与进程启动时间，
PID 复用或进程退出时只清理 `.data/run` 中对应记录；命令身份不符时继续拒绝管理。
此行为由 OCR 与前端启动/停止共用，不影响业务 Workflow 或数据库事务。

2026-10-03 日期入站修补（已部署本地）：`infrastructure/vision/structured.py` 的共享
技术响应模型在业务模型解析前拒绝 date/datetime 的数值及纯数字文本，防止被解析为
Unix 时间戳。对应可空值置空，当前候选保留并标记歧义，增加脱敏类型异常；
明确 ISO 日历格式沿用原契约，不推断时间、不改 Entity。API → Application →
Domain/Ports ← Adapter 依赖方向、Graph 和事实事务不变。95 项定向回归通过，
API/应用 Worker 健康；历史 Run 不重算，当前证据竞争和强制重读门禁未放宽。

2026-10-03 新 Run 定向修补（已部署本地）：普通标签—值框使用文本高度归一化的有界
右侧/下侧邻接，并校验中间当前标签阻隔；金额表头—唯一合计行交点单独处理。
未接受未知标签的检索候选只保留在技术绑定和审核层，不传播正式字段 unresolved，
不凭检索猜测制造重复标签；明确标签的未决关联仍参与当前源/页/子票内竞争。
审核候选按当前选中字段、值框、原文与最终验证状态独立标记，不能继承另一候选的
`current_association_verified` 或目录归属。明确入账日期标签与同页唯一可读日期
候选可校正 date/datetime 技术类型，不创建关联框、不生成时间。
仍保持 API → Application → Domain/Ports ← Adapter；业务 Entity、Graph 与事务不变。
后端 157 项和前端 33 项回归、前端构建及修改源码类型检查通过；真实收益仍待新运行验证。
API 与应用 Worker 健康，前端返回 HTTP 200；部署复用已有 GPU 镜像和容器，
未重新下载 CUDA、创建远程任务或改变线上自动通过门禁。

2026-10-03 部署状态：语义模式与当前图关联代码已部署，本地 API/Worker 健康；
业务迁移仍为 `20261002_0061_catalog_merges`，没有新增 Entity、Graph 或 Checkpointer 设计。
唯一三文档配对 Job 在首份检查点保存阶段隔离，新增关联诊断枚举已补齐持久化白名单并部署，
没有重新发起评估或回填报告。活动案例没有可追溯新模式，严格收益及审核框浏览器验收仍未完成；
下方旧轮次状态不代表本轮验收结论，详见 [项目状态](project-status.md)。

隔离记忆收益新门槛为至少 3 张互异原件与 3 个模板组，配对报告继续检查冻结 Gold 完整性、OCR 可用性、活动索引与 Gold 来源不重叠，以及 20% 待审下降、正确字段不退步、错误自动通过为零和 p95 额外耗时不超过 30 秒。模板 01/02/04 各一张组成当前新任务；模板 03 留在历史记录，不进入新任务。新门槛版本不回填旧报告，线上自动路由仍需严格收益通过。

OCR 检索候选与当前图字段证据分离：未接受且没有明确目录字段映射的标签不传播
至候选字段的 OCR 比对；明确映射的未决标签仍保留冲突门禁和人工审核。

图片原件分别生成视觉增强图与 OCR 未增强图，后者仅在页码和尺寸与前者一致时
用于 OCR Provider；PDF 保持既有渲染路径。OCR 输入选择不改变字段 Schema、
当前图坐标系、金额合计行唯一性校验或二人准入。该路径尚需隔离 Run 复核。

汇总金额 OCR 绑定失败仅输出字段、页码、固定原因码及候选数量的诊断事件；
只有原有的唯一合计标记和同列单一类型合格值条件满足时才产生值框。

记忆重读是首轮提取后的可选步骤。视觉 Provider 在此步骤失败时，Workflow 仅在
GraphState 已有首轮结果时回退，并照常执行确定性校验与人工审核；不得复制历史值。
首轮提取失败仍为失败，回退日志只记录技术原因码和 Trace。

OCR 金额证据在 Application 比对服务内按当前页合计行与列框定位；此前已部署核对。
带货币单位的“金额/税额”OCR 表头只匹配对应的 Schema display name，不视作内联金额；
OCR 把单位拆成独立文本时，纯“金额”“税额”正式标签也只进入同一合计行同列检查；
没有唯一标记、同列数值或类型证据则继续待审。该补充规则尚未重建复核。
“价税合计大写”不得成为数字金额证据。解析后仍须当前页唯一合计行、同列数值和
已接受字段绑定；定位失败、OCR 冲突或类型不明时继续人工审核。本轮解析修正待重建复核。
Qwen 入站适配仅对已知辅助数组形状错误降级：超长邻近文本丢弃并撤销推断类型，
非字符串校验标记丢弃且对应字段标歧义与异常；业务值不因辅助错误直接采纳。
若仍有其他 Schema 错误则维持原有限次重试和失败门禁。
本轮合入的局部重读只传递本次裁剪图中的标签框和值框坐标，不传历史值；
每 Run 标签模型建议按规范化证据去重并限制调用，案例字段检索至多 3 路并发。
只有已接受的当前 OCR 绑定及唯一标签-值关联才能进入局部重读，冲突继续待审。
本轮源码尚未重新构建和隔离复评；旧 Run 不自动重算，线上自动路由保持关闭。

隔离复评 Job `cde486b0125a4f2fa90ce9e57e7580b3` 在第三张首次远端 400 后隔离，
前两张检查点保留；未生成四张收益报告。Qwen Vision 适配器仅对已知的辅助证据
类型错误做保守清理，对不合 Schema 的可空业务字段置空并标记人工审核；
远端请求拒绝作为永久评估故障，不重复执行整张。2026-10-02 隔离 API、提取 Worker
和评估 Worker 已重建并核对健康。单张第四模板探针
`b656208ef8a74231ad5412e1072e4817` 完成但待审下降为零。
线上自动路由继续关闭；不能把流程探针当作严格收益验收。

隔离视觉 Provider 的入站适配仅对当前 Schema 已声明的叶字段移除 `invoice.`
证据路径前缀，并将 JSON 数字型候选规范化为文本。无法形成结构化内容的辅助
上下文占位不用于字段绑定；发票实体、证据覆盖和重复路径检查仍严格校验。
评估校验器从完整 `ExtractionResult` 计算当前图标签-值关联状态，向单字段决策
传递枚举结果；程序缺陷与结构化输出耗尽不应触发整张发票的 Provider 重试。
四张 Gold 配对收益尚未验收，线上自动路由保持关闭。

## 字段目录合并与发布（代码已部署，待隔离验收）

`FieldAliasLearningService` 仅选取当前租户、当前 Schema 下有效且已批准的来源别名，
预览规范化标签映射及上下文锚点冲突；合并记录在 PostgreSQL 保存来源 alias/decision ID、
摘要、操作者、原因和幂等键摘要。新目录先是未激活草稿，不能被提取检索。
字段语义投影沿用已有 Milvus 派生索引，完整性核对后由授权操作员显式激活；
目录与索引的活动状态在同一 PostgreSQL 事务更新。Milvus 别名切换失败不写活动状态，
PG 提交失败尝试恢复旧别名。跨存储切换不具备分布式事务，部署后仍需核对两侧状态。
新的评估漏斗只记录规则、当前图片区域、案例命中、聚焦和重读的脱敏计数及固定跳过码。
隔离评估 Worker 关闭字段标签模型的 `shadow` 调用；该模式原本返回确定性基线，
因此不改变评估字段路由，但减少独立远程调用。Vision 与 OCR 仍按配对流程执行。
配对评估在 OCR 合并前捕获同次 Vision 结果，不再为 Vision 组再次调用完整视觉模型。
Qwen 视觉请求级预算同时约束传输、Schema 和断线缩图恢复，总请求不超过三次；
客户端原有限流、熔断、超时与退避保持不变。该预算按单次 Provider 操作计算，
不同文档及局部重读仍分别消耗调用量。
单张探针显示非空待审字段不满足现有“空值 + OCR_ONLY”门槛；评估检索只针对
具当前图片区域的待审字段，不再对无法行动的字段发起案例检索。
非空字段局部重读探针的 1 个“错误自动通过”来自 `Decimal` JSON 字符串
尺度比较，与原图和 Gold 数值核对结果不符。评估改用类型化值比较；旧 Job
仍按原口径保留，非空自动应用及高风险字段放行暂未重新开启。
代码完成、隔离部署和严格收益结论分别验收，不因创建草稿或 HTTP 成功而宣称收益。

案例索引中的目录 Scope 是审批事实所属的来源版本，不随字段别名目录发布而改变。
检索在 PostgreSQL 读取活动案例索引实际投影的来源目录版本，核对其租户、Schema 及
标准字段集合后逐字段有界尝试；Milvus 仍按来源目录精确过滤，不能跨租户或绕过准入。
只在活动目录查询旧来源目录会形成假空召回，本轮已消除此版本错配。

配对收益评估的记忆组复用同次 Vision+OCR 基线和已绑定 OCR 证据；只对目录中存在
已批准别名或锚点的待审字段进行有界召回；仅对当前页区域唯一、基线值为缺失且
OCR 有唯一已绑定候选的字段重读。局部视觉响应只含该字段，最终结果仍使用原始
`InvoiceExtraction`。已有视觉值与 OCR 冲突不得凭局部重读自动消除。重读值来自当前图片，并与当前 OCR
候选及确定性规则重新比对；其他字段保持基线结果。召回案例仅用于选择核对字段，
Prompt 使用已批准的值盲目录提示，不传案例 ID 充当语义，也不传历史字段值。
评估检查点只保存受控原因码、OCR 状态及重读标记；旧记录缺少这些字段时显示未记录。
高风险日期、公司名和金额字段缺少定位明确的多源印证时保持待审。
买方、卖方名称同样要求已接受的 OCR 绑定与唯一当前图标签-值关联；否则留在人工审核，
不能仅凭视觉候选或格式校验自动通过。
评估资格、局部重读及空值补齐只统计已接受的 OCR 绑定，未接受候选保留为人工线索；
`unresolved`、`conflicting` 与多条已接受绑定仍阻断自动采用。
视觉远端请求失败日志只保留请求次数、图片
尺寸/字节数与响应格式大小等脱敏技术元数据，第三张首次 400 仍需后续归因。
目前字段证据没有可验证的标签框与取值框关联；对入账时间、公司名及三个金额字段，
仅有视觉/OCR 值一致仍保持待审。该限制同时适用于正常提取与配对评估，
待新增当前图片关联证据后才能考虑自动路由。

冻结 Gold 查看由 `MemoryGoldService` 在可信租户上下文中读取 PostgreSQL 模板组和
私有 Gold 对象；字段详情校验对象 checksum、Schema、原件及版本绑定，图片继续走
现有授权分页接口。HTTP Gold 读取路由与 Service 均要求评估读取权限，未冻结记录
不出现在该视图。前端 `#frozen-gold` 只做只读展示，不修改裁决事实。

本机 Compose 为 API、提取、评估及分段 Worker 指定公网 DNS，同时以 Docker
`host-gateway` 保留宿主机 OCR 地址；内部服务名继续通过 Docker DNS 解析。
这是隔离开发环境的网络配置，不改变生产部署或 Provider 契约。

## 本机 BGE 装配与 1024 维迁移

本地模型 Compose 服务只引用已有镜像并设 `pull_policy: never`；应用启动脚本的
`-Build` 不构建或拉取 GPU 模型镜像，缺镜像时显式失败。

`bootstrap.py` 通过既有 Embedding/Reranking Ports 装配两个内网 HTTP Adapter；
所有业务 Worker 从同一 `.env` 读取 `local` 选择，Compose 让调用方等待模型健康。
向量和重排服务均申请 NVIDIA GPU 并使用 CUDA PyTorch。两个服务通过共享卷中的
`flock` 串行占用 GPU；模型平时驻留 CPU，请求期间迁入 GPU、推理并迁回 CPU。
每次迁入前要求至少 1792 MiB 空闲显存，不满足时返回 503，不回退到 CPU。
两者各自单并发、只读加载本机模型目录，输出仍经维度/有限值校验。
技术日志记录锁等待、迁移和推理耗时及显存余量，不记录输入文本或向量。
两个本地 HTTP Adapter 从可信模型调用范围取得 `run_id`，从工作流 Span 取得父
`trace_id`，并从案例检索上下文取得独立的 UUID Trace；三者分别经 HTTP Header
传至模型服务，服务端只记录通过固定格式校验的标识。非 Run 场景允许 `run_id=null`。
该关联仅适用于新请求，不回填历史日志或以时间窗口推断模型调用归属。
反复迁移有固定开销，尚需部署后用真实负载核对整体耗时和资源峰值。
`0059` 从 `0058` 接续，将可重建 pgvector 列从 1536 改为 1024；
Milvus、业务和对象数据须按清库授权单独重置，Keycloak 身份库不属于清理范围。
旧 1536 维索引不能被 1024 维 Provider 检索或继续投影。

## 模型与 OCR 排障日志边界（代码待部署）

OCR provider/page 指标在单一 PostgreSQL 事务中写入；provider 行先 flush 再插入
带外键的 page 行，避免 ORM flush 顺序造成的外键失败。2026-10-01 的 Run
`run_86c2be8c31fe483dbdace102959dcffd` 已由数据库 ERROR 定位到该外键；
修复尚待提取 Worker 重建验证。重排 403 / `AllocationQuota.FreeTierOnly` 发生在
阿里云 MaaS 服务端，字段绑定保留待审降级，不改变业务 Schema 或 Workflow。

Qwen 客户端在现有模型调用事实之外记录可信任务技术 ID、受控请求形状、接口类别、尝试次数、HTTP 状态及
格式受限的远端错误码；不写请求内容、向量、远端消息或响应正文。字段语义绑定在失败时记录
确定性阶段和索引版本，保留原有待审降级。OCR 指标 Repository 的写入失败仅记录 Trace、
指标类别、SQLSTATE、约束名和异常类型；指标写库失败不改变 OCR 识别结果。
这些日志只用于新运行的排障，不能反推历史缺失字段或代替 PostgreSQL 持久化事实。

## 当前标签证据与记忆边界（代码待隔离验收）

`MultiSourceOCRComparisonService` 在当前子票内按页码、OCR 来源和坐标确认标签与值的
唯一归属；归属不明时保留审核候选，但不向模型或 OCR 比对提供该值。可选归属元数据
由 `FieldBindingEvidence`、Workflow State、结果序列化与 API Schema 同步承载，
旧检查点缺字段时默认未确认。批量原页 OCR 仍先过滤完整落在唯一子票区域内的框。
`FieldSemanticCatalog` 只提供当前有效目录；负向别名不在候选入口按文字剔除，
绑定策略只在其审批锚点与当前位置匹配时阻断；缺锚点的旧负向别名仅作先验。
标准字段备注仅解释字段含义和证据要求，不把任何观察到的标签文字写成固定排除规则。
除唯一标准字段外，目录命中也可进入 Qwen 标签模型的 `shadow` 提案；历史别名与
锚点仅为先验，模型不输出发票字段值，提案不改线上结果。

字段模型专属 off/on 配对评估仍缺逐标签冻结真值及 Job 契约，现有 Gold 的字段值真值
和案例收益 Run 不能替代。`apply` 配置门禁保持关闭，定向重读仍为 `off`；
视觉重读继续走既有单一 Workflow 的待审字段与召回字段交集，不使用历史字段值填充。
字段绑定待审候选也进入该交集，重读差异仅以脱敏数量记入日志。

配对评估的文档级脱敏检查点由 `MemoryBenefitBatchService` 经
`MemoryBenefitResultRepository` 写入 PostgreSQL，按租户、Job、文档及 Gold checksum、
数据集摘要和运行版本绑定；恢复时不重新调用已完成文档的 Provider。最终三路径齐全后
才聚合并写正式收益 Run。评估上下文中，401/403 或永久性 Application Provider 错误
穿过字段绑定/OCR 的普通降级路径，由 Evaluation Job 记录不可重试失败；在线提取
不受此策略影响。`0057` 迁移及评估 Worker 重建前，这些行为尚未在运行环境生效。
评估上下文内仅缓存同一 Service 实例、同一查询文本的 dense embedding，最多 512 项，
退出上下文即清空；不缓存字段值、OCR、rerank 判定或跨任务结果。

## 模型观测与效果边界（待部署验收）

`ModelCallRecorder` 在可信租户任务作用域收集脱敏应用层调用事件，经
`ModelCallRepository` 写入业务 PostgreSQL；`0056` 建立调用与决定事实表，`0058` 建立提案到人工事实的关联表。
`bootstrap.py` 注入 Provider、Worker 和只读 `ModelEffectivenessService`；Router 不访问 ORM。
每次作用域执行使用独立 `execution_id` 保存重启后的实际应用层尝试，汇总按任务和调用序号
归并逻辑调用。未知 Token/估算成本保持 `null`；SDK 隐含重试不单独可见，熔断不等于远程请求。
只有可信租户和评估读取权限能查询按时间、任务、批次或 Run 过滤的脱敏事实；
批次 ID 目前只在分票任务作用域中显式记录，不反推子票关联。

决定事件只记录候选数量、状态和安全原因码，不保存字段值、Prompt、向量或模型响应。
分票提案、字段标签模型、记忆质量建议、当前图片逐字段提案和定向重读已接入。
审核事实成功持久化后，按租户、提案 ID 和 Run/批次/资源作用域关联对应人工动作；
观测写入失败时业务事实仍有效，但关联缺失并产生脱敏告警。旧事件不根据结果倒推。
独立 Gold 配对评估与运行观测分开；字段绑定、分票、准入建议和 Harness 的
独立真值对照尚待建立，训练/晋升使用独立 Job 与门禁事实，不归入发票准确率。

后续对照口径：字段绑定以冻结人工字段映射为真值，对照关闭字段标签模型的既有
确定性绑定；分票以人工页组和区域为真值，对照人工确认前的规则分段；准入建议
以独立授权人员裁决及确定性硬失败为参照，对照无模型建议时的转人工路径；Harness
以隔离验证结果及任务预算为参照，对照不调用代码模型的现有失败/人工路径。
各对照需固定来源、版本与样本隔离，并分别报告分母、错误自动通过和耗时；当前
只有发票 Gold 配对收益与既有字段绑定 Suite 可读取，其他对照尚未实现。

配对 Gold 收益门禁版本为 `memory-benefit-gate-v4-diagnostic-overlap`：
至少 4 个模板组、每组至少 1 份不同原件，总数至少 4 份。该门槛用于配对收益
及定向重读启用；字段绑定 Suite 保持其独立的 20 文档/3 模板组门槛。
隔离环境另记录 `isolated-flow-v1` 流程验收：四份不同原件、四类模板、三变体结果完整、
OCR 有效、被测原件未进入活动索引时，`flow_acceptance_passed=true`。单人冻结 Gold
允许跑通流程，但 `single_annotation_case_count` 保留复核缺口；该状态不修改严格
`passed`、收益阻塞码、`benefit_status` 或线上定向重读门禁，也不能作为生产晋升证据。
活动索引的可用性按 PostgreSQL 中不可变的 `projection_contract` 校验，不解析
`index_version` 名称；`field_pattern_v1` 表示值盲投影格式，`legacy_values_v1`
可能仍含历史字段值，不能用于值盲配对评估。

Gold 的 `present` 字段要求当前原件定位和可见原文；`absent` 是经过原件核对的
真实空值，`unreadable` 是未知真值，两者在冻结对象中保留不同状态。
配对评估的逐字段判定保存 `scorable`：不可辨认字段不计入正确字段、待审下降或
错误自动通过；若模型对该字段自动接受，整次收益判定被阻塞。
`pending` 仅为前端草稿状态，不得提交或冻结。框坐标只作为可回看证据，
目前不触发定向识别，也不自动验证框内文本。
配对评估 Job 以活动值盲案例索引作为创建时版本绑定，不使用 Gold 中可为空的
历史索引字段；执行前和逐样本运行时再次核对活动版本，变化则拒绝完成。
被测原件 checksum 已在活动索引时，允许完成诊断性运行，但聚合结果记录重叠
样本数和 `indexed_gold_source_overlap`，强制 `coverage_sufficient=false`、
`passed=false`，效果状态保持 `insufficient_evidence`。诊断差值不得作为收益
或定向重读 `apply` 的门禁证据。
Evaluation Worker 挂载与 API 相同的来源卷路径并访问私有 Gold Bucket，
本机覆盖配置使用同一 OCR 与 Milvus 地址；任务创建仍只入 PostgreSQL 队列。
本机启动脚本默认启动 `evaluation-worker`，由它领取已入队的配对任务。
配对评估结构化日志以 `job_id` 贯穿入队、claim、Gold 校验、文档检查点、三个变体、
召回/定向重读、汇总和结果持久化；每个阶段仅记录开始/完成/失败、耗时和异常类型，
不记录原件、Gold 值、OCR 文本、Prompt 或模型响应。任务失败后记录持久化安全错误码、
尝试次数、是否再次调度及退避秒数；过期租约恢复记录数量，具体状态仍以 PostgreSQL 为准。
入队事件在 API 日志，执行事件在 Evaluation Worker 日志。
千问请求日志只在 `evaluation` 作用域关联可信 `job_id` 与模型调用 `attempt_number`，
不从请求正文推断业务身份或记录返回内容。
Gold 中的模型、Prompt 与目录版本只保存标注当时的来源事实；运行 Job 在创建时
绑定当前模型、Prompt、目录与案例索引，Gold 只要求 Schema 与当前评估 Schema 一致。

本机 OIDC Compose 覆盖文件使用 Docker 默认 DNS；当前环境已核对其同时解析公网
模型地址和 `host.docker.internal`。固定公共 DNS 会导致容器无法定位宿主机 OCR，
使配对评估因 OCR 不可用而失败。该配置不改变业务 Schema 或远程请求内容。
OCR 不可用由专用异常映射到 `evaluation.ocr_unavailable` 并按评估队列有限重试；
原件和 Gold 结构错误仍按原有不可重试分类处理。

## 3.0.0 案例受控迁移与 Gold 裁决

Gold 标注保存原件 checksum、完整字段证据及来源版本。首次提交时 Service 从
同租户 PostgreSQL 索引事实读取可召回的活动值盲 `index_version` 并固定到 Gold；无此索引时
可为空，后续标注沿用首次快照。客户端版本不能覆盖服务端绑定，冻结对象不追溯改写。
Gold 页面通过同租户案例准入 API 按 Run 筛选已批准、已审核且有效的 4.0.0 正例，
只把同原件唯一字段值作为未核对草稿；冲突值不自动选取，历史案例不生成原件定位证据。
页面另外从该 Run 的提取结果读取 18 字段作为独立的未核对草稿；自动通过字段不转为审核或准入事实。
提取值与批准案例值分列展示，均不能自动确定 Gold 状态或原件定位。
已批准的 `null` 值在页面显式标记为空值，不自动填入 Gold 状态。
页面按字段直接单行显示先前准入值，并区分空结果与准入接口读取失败。
旧 Gold 中的索引值仅作历史元数据。配对评估在运行时读取活动值盲案例索引，
投影与配对评估读取 PostgreSQL 索引版本的不可变 `projection_contract`，
不依赖版本名。新版本为 `field_pattern_v1`，投影前移除历史字段值；迁移前
的版本保守标记 `legacy_values_v1`，不能仅更名后用于值盲收益评估。
`0060` 迁移只增加索引版本契约列，不改既有投影和 Collection；部署须先迁移，
再更新使用索引契约的 API、投影 Worker 与评估 Worker。
新的案例投影一律去除历史 model/reviewed 值，不存在保留值的投影分支。
`legacy_values_v1` 是只读隔离标记：Worker 跳过，准入不再向其登记投影，
提取检索不查询该 Collection，激活和配对评估也拒绝该契约。
记录同 checksum 来源重叠并把实际索引版本写入脱敏判定及评估 Run。活动索引在
单样本运行中改变或跨样本不一致时，拒绝出具配对结果。

`0055` 增加 `example_schema_migrations` 来源/目标唯一映射及源行、快照 checksum。
受控 CLI 先按上海日期与当前准入状态筛选，逐项验证租户、Run、字段类型、证据引用和
本地/S3 原件 checksum；写入前在私有持久卷保存源行快照。目标案例沿用案例 Repository
的语义 fingerprint、replay key 与 feedback 幂等规则，在同一 PostgreSQL 事务写为
4.0.0 `pending`，旧审核人和模型/Prompt 来源保留，旧准入决定不复制。
迁移后按当前 18 字段 Schema 解码旧结果，复用 `bootstrap.py` 装配的提取 Validator
与 `DeterministicMemoryQualityValidator` 重新计算质量信号，并经准入 Repository 的
幂等写入保存当前策略评估。旧 Run 不能直接交由新版准入 Worker 解码；评估不改变
`pending` 决定，也不触发模型建议、自动批准或投影。
本机目标案例 2 条已迁移，旧索引仍活动；索引投影、激活与收益评估未执行。

Gold 页面使用 `MemoryGoldService`、`GoldAnnotationRepository`、`DocumentProcessor` 和
私有对象存储 Port。Router 只调用 Service；来源列表、原件页与完整标注读取均按可信租户和
`evaluation:run` 限定，响应禁用缓存。裁决读取包含原件及标注 checksum，提交经
PostgreSQL 锁定的 checksum CAS；单份确认在审计与界面中明确为单人确认。
来源列表标记 `unannotated` 时前端不查询尚不存在的 Gold 案例；首份标注提交后再读取。
来源列表的 Run 创建时间使用公共展示函数转换到上海日期，不修改 API 响应中的时间戳。
审核字段绑定允许人工依据当前原件选择标准字段或非目标字段；不按标签文本固定拒绝。
Worker 将确定性的无效审核决定单次终止，保留 Run 待审并记录脱敏错误码；
批量审核弹窗按同一 Run 查询后续状态，不用提交响应代替完成结果。
MinIO `invoice-gold` 已创建并检查私有性，但 API 镜像尚未重建，代码和页面未完成隔离验收。
Gold 对象存储现在按 `memory_gold_bucket` 独立组装，允许原件继续使用本地存储；
启用 Gold 时仍须配置 MinIO endpoint、凭据及私有 Bucket，并在启动时验证 Bucket。

字段语义索引登记由 `MemoryGovernanceService` 校验请求的 Schema 版本是否等于当前
`InvoiceExtraction` 版本，并将无可投影目录的输入映射为 400。前端通过同租户字段
目录查询预填 Schema 与 Catalog 版本；登记不执行 Milvus 投影或激活。
字段索引健康查询经 Router、`MemoryGovernanceService` 和投影 Service 调用既有
`IndexIntegrityVerifier`，按可信租户与索引版本比对 PostgreSQL 投影 checksum 和
Milvus 强一致清单。Milvus Adapter 查询前仅检查 Collection 是否存在；缺失时返回
空清单，不执行创建或加载。检查失败以 `check_failed` 和脱敏原因码返回，查询不改变
投影状态，也不替代激活门禁。
案例索引健康读取沿用同一 Router -> `MemoryGovernanceService` -> 投影 Service
边界，通过 `IndexIntegrityVerifier.verify_examples` 对同租户、同版本的
PostgreSQL 合格案例投影与 Milvus 强一致 checksum 清单做只读比对。
缺失 Collection 返回空清单，不创建索引；无投影、投影未完成、清单失配及
检查异常分别返回非健康状态，且不修改激活状态。

## 字段标签智能匹配（代码已接入，待隔离验收）

Raw OCR 比对现在将有定位、短字段标签形态且具备邻近值的未知标签送入字段绑定，
每次最多八个；来源仍受批量子票的原页区域唯一归属过滤。绑定结果作为当前文档
`FieldBindingEvidence` 保留供审核，远程失败留下待审证据。Provider 只读取经筛选的
邻近标签、位置关系和值类型；唯一归属且通过过滤的当前短值可用于模型判断，
模型候选评分时不获得目录精确命中权重。
标签不按字面固定排除；此增量未做隔离验收，不改变本机
`shadow/off` 模式。含新标注目录的激活要求显式提供同租户冻结字段绑定 Suite Run，
核对版本、数据集隔离、20 文档/3 模板组、正确绑定不下降及错误自动绑定为零；
缺证据仍拒绝激活。字段模型 `apply` 的专属模型前后配对评估仍未实现，配置校验
在该门禁完成前拒绝字段模型 `apply`。
在线定向重读的 `apply` 由 PostgreSQL 最新配对收益和当前运行版本逐次校验，
门禁失败返回原提取结果；配置层不再无条件拒绝生产环境的模式值。

人工绑定审核使用 `map` 或 `ignore` 决定。`ignore` 要求标准路径为 `null`、原因非空；
`FieldSemanticBindingService` 将当前证据标记为 `ignored` 并保留审核提交事实，
不调用别名学习服务。后续 Validator 排除该证据的重复绑定待审，但仍逐项判断发票字段值。
旧的 `map` 提交缺少 action 时按原契约解析；Workflow 与 PostgreSQL 恢复均保留决定。

`FieldSemanticCatalog` 只组合固定 Schema 字段和同租户当前有效目录中的已批准别名。
`compact_field_label` 仅在比较时去除汉字间排版空格，原始标签仍保存在证据中；
紧凑匹配冲突强制待审，Raw OCR 标签发现使用相同规则。

`FieldSemanticBindingService` 先执行原有确定性目录、索引与重排。未自动接受且
没有目录精确候选时，独立 `FieldLabelMatchingProvider` 可向 Qwen 发送当前可见标签、
页码/坐标、值类型、受限当前相邻值、已批准上下文标签和版本化的 18 字段定义；
相邻值只接受短文本并排除数字、邮件与长文本，不发送原始图片或历史值。
模型只返回受限字段路径和等义/歧义/不相关判断。`bootstrap.py` 组装
Provider，远程失败沿用原待审决策，不产生模型授权。

新策略 `off/shadow/apply` 默认 `off`。`shadow` 只写脱敏决策差异；`apply` 由
确定性 Policy 要求模型与检索/重排首选一致、当前标签有定位及相邻值证据、类型兼容、
无负向冲突，并满足默认匹配得分 `0.85` 与分差 `0.15`。技术决策摘要保留目录、索引、
策略、模型及 Prompt 版本；得分不代表概率。未激活别名、历史字段值和模型建议均
不能直接填充业务结果。本机当前关闭远程标签匹配与查询改写；再次启用时默认使用 `qwen3.8-max` 并需控制调用次数。此前旧 Schema
容器已验证该模式，本次 `4.0.0` 修改尚未重建或隔离验收。同名标签在不同票据的含义
由当前值和上下文判定；有效负向别名仍是自动绑定阻塞项。隔离样本尚未验证错误自动通过数与额外耗时，
生产启用仍待验收。

本机 Compose 的 API、提取 Worker 和分段 Worker 均通过
`http://host.docker.internal:8277` 访问宿主机 PaddleX OCR；容器内的
`127.0.0.1` 指向容器自身，不能用于访问宿主机 OCR。

## 审核续领与同义名标注（代码已接入，待隔离验收）

审核详情仅按可信租户返回，同一可信 actor 的有效租约可通过 `resume` 携 revision 进行
PostgreSQL CAS 轮换并追加审计事实；旧 token 随 revision 失效。前端 token 只保存在内存，
刷新后用户主动续领，到期通过原 claim 路径领取。409 重新读取权威任务状态。
批量审核弹窗在组件存活期间仅保留同一 review ID、revision 的有效内存租约；重开后
重新读取权威任务，版本变化即清除旧 token 和草稿，并提供续领、到期重领入口。
批量字段决定须由审核人逐项选择，不预选“确认正确”。
批量审核弹窗的同义名入口仅传当前子票 `run_id` 至现有标注视图；标注服务按租户和该 Run
绑定的子 Document 读取逐页图像。用户在子票页框选标签并独立提交，审核租约与标注事实分离。
字段绑定审核的下拉范围为固定 Entity Schema 的 18 个字段，模型候选仅作提示；
后端按当前目录验证人工选定路径，并继续要求原件证据与审核原因，不由别名自动填值。

`FieldAliasAnnotationService` 通过 BusinessQuery、DocumentReference、FileStorage、
DocumentProcessor、RawOCR、Vision、FieldAliasLearning 和 FieldSemanticProjection Port 组合；
Router 不访问 ORM 或 Provider。`field_alias_annotations` 保存同租户原件 checksum、Run、
页码、归一化区域、可信审核人及候选引用；`field_alias_suggestion_jobs` 保存有界异步任务、
租约和脱敏失败码。Worker 有限重试，仅返回可定位的标签候选；人工必须对照原件确认，
不能据建议直接填充字段值。标注生成 pending 候选，审批由现有目录治理完成。
已审批 Catalog 必须完成投影。案例记忆配对收益不能充当字段语义评估；含新标注的
目录版本须引用字段绑定 Suite 的冻结留出结果，通过版本、覆盖率、正确绑定及错误自动
绑定门禁后才能激活。旧版本回滚只允许曾经激活且投影有效的版本。当前无合格 Run，
不宣称新别名已可在线受益。
待治理别名的同意、拒绝及软删除经 Application Service、租户作用域、revision CAS 和幂等审计写入。
已移除文档、模板组、审核人数及来源审核人差异门槛；字段标签碰撞、冲突映射、权限及当前图片
证据约束仍生效。PostgreSQL 来源事实累计提供申请次数，不受支持窗口影响。已存在的同标签映射
只累计新来源，不重复进入审批；其他策略版本产生的同映射候选被拒绝。
治理页面以当前 Schema 目录定义生成标准字段路径选项，409 按后端冲突原因提示并重读候选；
标准字段名称碰撞时保留拒绝操作，禁用批准操作。
别名目录与候选来源 Repository 使用 `INSERT ... RETURNING` 区分新建与冲突重放；
新建时写入候选上下文锚点，随后再核对不可变元数据。旧实现依赖驱动 `rowcount`，
在本机 PostgreSQL 返回 0 时跳过锚点并导致审批 409。修复代码待部署与隔离验收；
已登记但没有别名的草稿目录不处于活动状态，原候选 revision 可在部署后重试。
锁定使用 `suspended`，软删除使用 `invalidated`；按租户和规范化标签处理所有目录版本中的别名副本，
使相关派生索引失效，保留原始标注、决定与审计。需运行 `0052`、`0053`、`0054` 迁移。
无候选聚合的历史目录别名通过独立 Application Service 入口处理，记录逐别名决定；
有候选聚合的别名仍走候选 revision CAS。历史目录记录不推算申请次数。

隔离验收清单：同人刷新/双页面/过期/他人租约、409 与幂等、跨租户 404；
图片与 PDF 逐页框选、OCR 漏字、错误建议、重复样本、双审核人支持与冲突；
目录审批后投影、配对门禁、版本切换与回滚。聚焦单元测试及前端构建已执行，
真实发票验收尚未执行。

## 多票批次边界（待隔离验收）

`invoice_batches`、`invoice_batch_files` 和 `invoice_batch_items` 只保存批次、原件、
票据区域/跨页归属及子 Run 引用，不改变固定的 `InvoiceExtraction`。API Router 仅调用
`InvoiceBatchService`；分段 Worker 使用 PostgreSQL claim/lease/fencing 和既有
DocumentProcessor、OCR、Qwen 视觉 Provider。分段提供当前图片的区域建议，不提供字段值。
每个源文件分段建议须由用户确认；全部边界确认且合计不超过五票后进入
`awaiting_submission`。确认过的边界在最终提交前可按文件 revision 再次修改。
`POST /api/v1/invoice-batches/{batch_id}/start-extraction` 按批次 revision 显式转入
`extracting`；仅此状态的批次由 Worker 按票据区域生成独立子 Document，并复用现有
ExtractionWorkflowService 的异步队列。提交后边界只读。子文档和 Run 幂等键分别绑定裁切内容
checksum、已持久化子 Document；恢复时优先使用已关联的子 Document，且单批派发异常
不阻塞其他待派发批次。原始审核事实仍属于单票 Run；跨页同字段 OCR 候选不一致由既有
确定性 Validator 路由到人工审核。源页区域保存在 PostgreSQL，前端
仅在受信租户内预览原件。子票从原始图片或 PDF clip 生成；PDF clip 质量不足时最多
重渲染一次至 300 DPI，仍受像素预算限制。子 Document 与源区域在 Run 入队前持久化，
原生尺寸用于质量校验，低质场景的整页 OCR 只采纳唯一落入当前票据区域的文字框。
这些 OCR 观察仅供比对，不能越过当前图片证据自动确认字段。该代码链路尚待同页多票、
跨页归并、低质票据和故障恢复的真实发票隔离实测。
`GET /api/v1/invoice-batches/{batch_id}` 按可信租户返回批次和各票 Run 引用；前端
允许在会话结束后输入批次编号重新读取，不持久化发票结果到浏览器存储。
`GET /api/v1/runs` 与 `GET /api/v1/invoice-batches` 各返回最多 30 条当前可信
actor 创建的单票 Run 或批次，按 `created_at` 倒序；批次子票 Run 不进入单票列表。
单张工作台通过 Run 的 `document_id` 调用 `GET /api/v1/documents/{document_id}/preview`；
Router 仅调用 `DocumentAccessService`，后者按可信租户读取原件。端点要求
`DOCUMENT_READ`，返回原始媒体类型并禁用缓存；前端通过 Bearer Token 获取临时 Blob URL，
选中文件时先使用本地 Blob URL，上传后替换为服务端原件；切换 Run 或离开页面时撤销，
不保存原件到浏览器存储。
创建人写在 PostgreSQL `created_by`，来自认证上下文而非请求参数。旧记录缺少
创建人时仅保留按 ID 查询能力，不进行不可靠的历史归属回填。
批次创建事务先写入 `open`，上传和提交随后更新批次阶段。`dispatched` 后子 Run
状态各自由 PostgreSQL 保存；批次查询在读取时汇总为当前可见状态，避免复制一套
可能与子 Run 不一致的终态。前端最近批次列表定期重读此状态。

应用镜像的 pip 依赖下载使用 BuildKit 缓存挂载和有限网络重试；缓存仅属于构建环境，不进入运行镜像。

pytest 缓存由 `pyproject.toml` 的 `cache_dir` 统一放在
`pytest_cache/.pytest_cache`；pytest 创建缓存时的临时目录位于同一父目录。

## Code Generation and Self-Healing Harness

Harness 采用独立的确定性 Application 状态机，不新增 LangGraph、Agent Graph 或开放式 Agent Loop，
也不改变现有发票识别 Workflow 和 `InvoiceExtraction` Schema。固定阶段为：

```text
prepare_task -> inspect_repository -> retrieve_code_context -> generate_patch
-> validate_patch -> execute_in_sandbox -> evaluate_result -> repair_or_finish
```

Repository Snapshot、Patch、Execution、Watchdog、Postmortem 和审计事实由 PostgreSQL 保存；代码 CAST
和向量索引是绑定 `repository_id`、`snapshot_id`、`revision` 的脱敏可重建派生数据。Parser、Code Model、
Embedding/Reranker、Code Index 和 Sandbox 均只能通过 Application Port 接入。

当前 Harness 已完成 Domain/Port 契约、版本绑定、固定 Runner、Snapshot/结构化 Patch 校验、Python
AST/结构化参数与本地精确检索适配器、PostgreSQL 首版事实迁移与 Task/Postmortem/Repository Source Registry
Repository、Snapshot/Patch/Execution/Watchdog 事实写入、Task claim/lease fencing、通用 Harness
Worker、API/Composition Root 装配、共享隐私 Trace/低敏 Metrics
Adapter，以及默认拒绝 Sandbox 边界；尚未完成 Source Registry 注册/更新治理 API、运行时 reload、
真实 Tree-sitter/CST 多语言 Adapter、代码模型、代码 Milvus 或 MicroVM。首版迁移和 Repository
尚未在真实 PostgreSQL 上执行验收。缺少这些能力时
必须返回稳定受限状态并 fail closed，不得执行生成代码或伪造检索结果。详细边界见
`docs/superpowers/specs/2026-09-24-code-generation-self-healing-harness-design.md`。

执行预算包含最大尝试次数、墙钟时间、Patch bytes、文件数、修改行数、Patch operation 数和模型
Token 数。结构化 Patch 只能基于同一 Snapshot 的原始 UTF-8 byte 坐标一次性重建；校验拒绝路径越界、
保护文件、checksum/version 不一致、重叠区间、重复锚点和 Python 语法失败，并记录 AST 结构变化。
可信 `trace_id` 贯穿 Task、Workflow、Postmortem source event 和低敏 Span；Metrics Adapter
额外记录阶段耗时和可选 Token 统计，但仍只是进程内低基数指标，不是资源技术 ID 的持久化审计存储。

Postmortem source event 已具备幂等事实写入、独立治理 Application Service、HTTP 路由、
可信 actor/RBAC 和 revision CAS admission Repository；长期代码经验检索投影仍未实现，不能将
`approved` 字段存在误认为经验已可检索。

## 对象存储边界

`DocumentIngestionService -> FileStorage` 是唯一上传调用方向；API Router 只调用 Application
Service。`bootstrap.py` 根据 Pydantic Settings 组装 Local 或 S3-compatible Adapter。原件、渲染图
和派生文本通过固定 `ObjectKind` 映射到三个独立 private Bucket，客户端不能指定 Bucket/key。
隔离 Compose 使用 Local Adapter 时，API 和提取 Worker 必须将同一 `invoice_documents` 卷
作为相同的绝对存储根目录；否则上传成功后 Worker 仍可能找不到原件。
S3 启动检查读取 Bucket ACL 与 Policy；`Allow` 的 Principal 数组包含通配符或使用
`NotPrincipal` 时拒绝启动。该代码检查不能替代真实 S3 权限与匿名访问验收。

上传安全校验完成后计算 SHA-256，Adapter 使用不可覆盖的稳定对象键写入并执行 HEAD/checksum
验证。Document 与 `stored_objects` 在同一 PostgreSQL 事务登记；MinIO/S3 不参与数据库事务。
`stored_objects` 是生命周期事实源，Bucket 不能反向决定业务状态。预签名 URL 仅作为瞬时响应，
不写数据库、日志或审计。

`StorageLifecycleService` 通过 PostgreSQL claim/lease 处理删除。到期对象先撤销读取授权，再执行
幂等对象删除；不存在按成功处理，权限错误不重试，临时网络错误保留待重试状态。Phase One
migration 保留历史 `local://` 引用并标记 `migration_pending`；生产切换 S3 前必须完成内容复制和
checksum 校验，Phase Two 收口不得猜测历史文件大小或伪造迁移完成。

## Dependency rules

```text
domain          -> Python standard library + Pydantic business schemas
application     -> domain + application ports
workflow        -> domain + application ports/use cases + LangGraph
infrastructure  -> domain + application ports + external adapters
api             -> application-facing contracts + FastAPI
bootstrap       -> config + application + workflow + infrastructure
main            -> api + bootstrap + config (process entry/lifespan only)
```

`bootstrap.py` 是 Composition Root，负责构造具体实现和 application service；`main.py`
只将这些依赖注入 `api.main.create_app()` 并管理 lifespan。`api` 不依赖 `bootstrap`、
`workflow`、ORM、Checkpointer 或模型 SDK。除 Composition Root 外，协议层不得直接实例化
模型客户端、数据库连接、文件存储或向量数据库。

## System boundary

核心发票 Workflow 边界是 invoice/image/PDF extraction、字段证据、确定性验证、HITL、结果持久化和
受限纠错 Few-shot；独立 Accounting 与 Transaction Domain 不直接改写该 Workflow 或
`InvoiceExtraction`。不存在 Insights/Chat Agent、Supervisor/Multi-Agent、客户支持或情绪分析模块。LLM 只执行结构化视觉提取，不决定 Graph
路由，不调用工具，也不维护开放式记忆。
历史交易候选与当前同租户已完成 Run 派生快照不一致时，确认和驳回仍被阻断；授权 Reviewer
仅可通过现有幂等、revision/CAS 审核路径升级为 `escalated`，附固定脱敏来源原因码并保留原候选。

## Authentication and authorization

本地开发使用 `docker-compose.yml` 与 `compose.local-oidc.yml` 组成的单一
`invoice-intelligence` 项目。迁移后的 Keycloak realm 仍名为 `invoice-acceptance`；
这是 issuer 的稳定标识，不代表另有独立 Docker 项目。
浏览器端采用 Authorization Code + PKCE，令牌仅保留在会话存储；API 仍通过
`OIDCJWTAuthContextProvider` 校验签名和 claim，并以既有 RBAC 决定权限。
OIDC 模式禁止缺少 Bearer Token 时回退到固定 `local-developer` 身份。
角色成员关系由 Keycloak 管理，PostgreSQL 只保存业务/审计事实。
隔离环境已核验两名独立账号的 PKCE 登录、JWT 签名及角色隔离；这不等于审核、准入或检索闭环验收。

HTTP 安全链固定为 `Bearer Token -> OIDCJWTAuthContextProvider -> AuthContext ->
AuthorizationPolicy -> TrustedTenantContext -> Application Service`。OIDC Adapter 位于
Infrastructure，JWT SDK 不进入 Domain；API middleware 只安装可信上下文和执行路由权限检查，
Router 仍只调用 Application Service。既有 Memory Service 权限检查继续作为第二道门禁。

Token 的签名、算法、过期时间、签发时间、issuer 和 audience 必须通过验证，Keycloak
`realm_access`/目标 client `resource_access` roles 与 scope 由确定性 Policy 映射为权限。
JWKS 只导入允许算法的签名密钥，忽略同一文档中的加密密钥；单个不支持的密钥不得
阻断有效签名密钥的加载。
`tenant_id` 和 `reviewer_id` 只读自可信 claim，普通 Header、Query 和 Body 无权覆盖。
生产配置禁止 demo tenant、HTTP issuer/JWKS 或关闭 TLS 验证。

资源 Repository 保持 `tenant_id + resource_id` 联合过滤。系统不会执行 tenant-agnostic 存在性
探测；不存在与跨租户访问均返回 404，并写入同一类脱敏安全审计事件，避免资源存在性侧信道。
身份/RBAC 注册事实和安全审计属于 PostgreSQL；Token、Authorization Header 和 API Key 不落库、
不进入日志。

## Deterministic workflow

记忆增强沿用现有单一 Workflow：召回的合格案例仅形成值盲字段模式，已批准字段目录提供
正负别名；历史字段值和自由文本纠错原因不进入第二次 Vision Prompt。新建
`field_pattern_v1` 投影契约下派生 Milvus 投影不含历史字段值，审核事实仍只在 PostgreSQL。
OCR 当前页唯一绑定区域可触发一次受限裁剪重读，默认 `off`，`shadow` 不改结果，`apply`
须再通过当前证据核对、OCR 重比较和原确定性 Validator。该代码入口尚未通过真实样本收益
验收，生产路由不得启用。离线标注 JSONL 的身份字段只是声明，不替代 OIDC/RBAC 审计；
在线 Gold API 从可信上下文读取标注人/确认人身份；有评估权限的账号可在一份完整标注后自行确认冻结。
完整 18 字段和当前图片证据写入专用私有 S3/MinIO 对象，PostgreSQL 只保存
文档归属、操作者身份、版本、对象引用、checksum、两份标注有分歧时逐字段 `first/second` 裁决选择和冻结事实。单人确认来源仍保留，不能表述为独立复核。
专用 Bucket 未配置时接口拒绝写入。
标注对象、PostgreSQL 冻结事实与评估索引仍需真实隔离验收。
效果查询由只读 `MemoryEffectivenessService -> MemoryEffectivenessRepository` 读取同租户
审核、准入、当前合格投影、召回 Trace 和 Evaluation Job；配对收益独立读取
`memory_benefit_runs`。API Router 不接触 ORM。`insufficient_evidence` 不因召回或索引数量
变为收益结论。冻结文档通过现有 Evaluation Job claim/lease 队列调用三变体；结果与逐字段
脱敏判定写入 PostgreSQL `memory_benefit_runs` 和 `memory_benefit_judgments`，按字段、
模板组、图片质量、OCR 状态和受控错误类别汇总，Job 完成时
再次核对租户、数据集摘要和版本。相关 migration 为 `0046` 至 `0049`，尚未在目标库执行；
重读持久证据也未接入。目前只有本机 MinIO，独立异机 MinIO 加密备份与恢复演练未完成，
禁止生产灰度和 `apply`。

隔离 Compose 的 HTTP API 只在业务 PostgreSQL 同一事务登记 `extraction_runs` 与
`extraction_work_items`，立即返回 `received` 和 `run_id`。独立 `extraction-worker` 通过
PostgreSQL claim/lease 领取 start/resume 任务，使用共享 PostgreSQL Checkpointer 执行下方
同一个 Graph；重启时按 `thread_id` 的现有 checkpoint 继续。队列租约更新与完成采用 claim token
条件写入，审核恢复还固定提交时的 checkpoint ID，不能把旧决定送入下一轮 interrupt；
业务结果仍由原有 `run_id` write-once 规则保护。审核提交先验证可信审核人和任务租约，
并在入队事务中再次锁定审核任务校验 revision、租约与 Reviewer；待执行恢复期间禁止取消、
转交、重新领取或过期回收。入队后返回 `execution_status=queued`；页面按 `run_id` 查询权威结果。开发机默认
同步路径不变。该异步路径的迁移和双进程恢复尚未隔离环境验收。

```text
prepare_document
  -> extract_invoice (baseline)
  -> retrieve_correction_context(current extracted facts)
     -> reviewed-example Milvus OR tenant-scoped pgvector fallback
     -> no match -> validate_extraction
     -> scoped matches -> extract_invoice(dynamic Few-shot) -> validate_extraction
     -> accepted -> persist_result -> save_correction_memory -> END
     -> review_required -> request_human_review
                           -> interrupt()
                           -> Command(resume=HumanCorrection)
                           -> apply_human_correction
                           -> validate_extraction
     -> rejected -> FAILED -> END
```

该流程使用一个 `StateGraph`。条件边全部调用 Python 路由函数，不使用 Supervisor、
Multi-Agent 或由 LLM 决定路由。歧义、缺失、不可读字段和 validation anomaly 均进入
`pending_review`；状态先写入业务库和 Checkpoint，再进入 `interrupt()` 节点。

恢复必须使用相同 `thread_id` 调用 `Command(resume=...)`。LangGraph 会从中断节点开头
重放，因此该节点在 `interrupt()` 前没有副作用。最终结果按 `run_id` write-once；相同内容
重放视为成功，不同内容拒绝覆盖。纠错事件 ID 不含易变创建时间，由 run/document 和稳定
事件内容计算；向量 source ID 唯一，恢复重放不会重复增加纠错模式计数。

Milvus 审核案例检索启用时，`retrieve_correction_context` 只走
`ReviewedExampleContextProvider`，不会同时查询旧 pgvector 记忆；Workflow 不再向旧 pgvector
写入新记忆，pgvector 只在企业案例 Provider 不存在时作为已有数据迁移/开发回退。两条路径不会
长期双查询。

## Multi-tenant boundary

```text
trusted authentication/gateway
  -> request.state.trusted_tenant_context(tenant_id, actor_id, permissions)
  -> FastAPI dependency
  -> Application Service
  -> tenant-scoped Repository / Retrieval Scope
```

除健康检查外，HTTP Adapter 不读取 `X-Tenant-ID`，也不允许 Body/Path 覆盖租户。`documents`、
`extraction_runs` 与所有案例/索引状态均保存技术字段 `tenant_id`；查询资源时必须同时匹配租户和
资源 ID。原始纠错事件和审核案例写入 PostgreSQL 时还会校验租户、运行和文档归属，人工审核
请求中的 `reviewer_id` 必须等于可信 Actor。`tenant_id`、Index/Model/Prompt 版本均不属于
发票业务字段，禁止加入 `InvoiceExtraction`。

旧记录升级到 migration `20260901_0009` 时先归入 `__legacy_unassigned__` 隔离租户。系统不会
猜测历史归属；管理员完成显式映射前，普通租户无法访问这些记录。

## HITL lifecycle

### Human Review Task Service

`ReviewTask` 是独立于 LangGraph Checkpoint 的 PostgreSQL 业务聚合。Workflow 进入
`pending_review` 时幂等创建或重开任务；API 通过 `ReviewTaskService` 执行 tenant-scoped 查询、
原子 claim/lease、release、reassign、cancel 和 expiry recovery。每次状态变更均递增 revision，
CAS 失败返回冲突，跨租户资源不暴露存在性。reassign 清除原审核人的 lease 并创建定向
`pending_review` 分配，只有目标 Reviewer 能重新 claim 并获取新 token。

提交路径为：可信 Reviewer + lease 校验 -> `Idempotency-Key` 绑定 -> 现有 LangGraph resume ->
HumanCorrection/CorrectionEvent 与 memory recovery outbox 事务 -> task `submitted` -> 最终结果
write-once -> 记忆准入 Worker。审核事实事务、结果事务和记忆事务互不回滚。

```text
received
  -> processing
  -> review_required
  -> persist WorkflowStatus.pending_review + review_tasks
  -> interrupt()
  -> POST review + Idempotency-Key
  -> Command(resume=HumanCorrection) with original thread_id
  -> schema-valid correction + CorrectionEvent + resolve review
  -> validate again
     -> pending_review (repeat) | completed | failed
```

`thread_id` 只定位 Checkpoint，`run_id` 只定位业务执行，`document_id` 只定位原始文档。恢复
接口不接受客户端提供存储 URI、checksum 或替代 thread ID。无效人工修正不会覆盖提取结果，
而是更新 review reason 并继续保持 `pending_review`。

## Field-level validation

验证层只使用可观察或可重算信号，不读取模型 confidence。页面图像经 Pillow 独立计算
清晰度与分辨率；字段结合缺失状态、Pydantic Schema、金额/税额一致性、日期/币种/编号
格式、Vision 候选和显式歧义、Provider anomaly，并可选比较独立 OCR 候选。

每字段输出 `ValidationSignal[]`、合成分数和 `FieldDecision`，路由值严格为
`accepted`、`review_required`、`rejected`。全局阈值由配置提供，字段路径可通过 JSON 做
稀疏覆盖。`rejected` 仅用于质量信号达到拒绝阈值的不可用文档；业务/格式/候选冲突进入
人工审核。审核请求明确返回当前值、候选、触发规则、原因和所需操作，不自动选择候选值。
前端审核决定不预选，缺少明确字段决定时阻止提交；准入列表以 `reviewed_value` 表示人工审核值，
修正案例另列 `model_value`，否定案例显示否定语义，不将空审核值展示为修正值。
人工执行 `confirm_correct` 或 `correct` 后，该字段以 `HUMAN_CORRECTION` 证据终止图像、OCR、
格式和业务规则的重复审核，但完整 `InvoiceExtraction` Schema 校验始终保留。

OCR 是 application port，Composition Root 在显式启用时构造 Infrastructure Adapter；默认关闭，
此时不会产生 OCR 信号或扣分。同一批规范化临时页面同时提供给 Vision 与 OCR，请求可有界并发，
合并顺序固定为 Vision、Vision 字段绑定、OCR、集中比对。原始 OCR 行只在单次请求内存在；
Checkpoint 仅保留字段候选、来源引用、页码、位置、未校准分数和原因码等技术摘要，不保存图片、
Base64、完整 OCR 响应或原始行文本，也不把技术元数据写入 `InvoiceExtraction`。

统一开发脚本只使用宿主 PaddleX `127.0.0.1:8277`，启动前检查回环端口可绑定，
可后台启动并校验 `/ocr` 契约；提取 Worker 通过 `http://host.docker.internal:8277` 调用。
本机 OIDC 覆盖文件将宿主 API 映射到 `127.0.0.1:8200`，容器内仍监听 8000。
统一启动脚本的 `-Build` 只重建应用镜像；模型镜像缺失时才构建本地 CUDA 依赖。
`scripts/manage-intelligence.ps1` 管理 Docker API/Worker/依赖及本地 OCR；可选托管 Vite 前端。
仅对已记录并核对进程身份的本机进程执行停止，不构建或启动 Docker OCR。
项目不再提供 Docker OCR 镜像构建或 Compose OCR 服务配置。

本地 PaddleOCR 运行基线固定为独立 `.venv-ocr`、`gpu:0`、回环地址
`http://127.0.0.1:8188`、PP-OCRv6 Small 检测/识别模型及版本化 Pipeline 配置
`conf/ocr/ppocrv6_small_v1.yaml`，详见 [`local-ocr.md`](local-ocr.md)。不要使用
`--pipeline OCR`，因为该注册名会加载 PaddleX 默认的 `PP-OCRv6_medium`。Infrastructure
`PaddleXOCRHttpAdapter` 通过 `RawOCRProvider` 输出未绑定的行级技术观察；
`DeterministicMultiSourceOCRComparisonService` 使用当前 `FieldSemanticCatalog` 和
`FieldSemanticBindingService` 做字段对齐，再按 canonical field path 聚合并形成确定性多源判断。
OCR 不得直接写入业务 Entity 或覆盖当前图片证据；比对冲突和绑定不确定只通过既有验证器进入
人工审核。审核请求展示有界的 Vision/OCR 来源、候选、页码、位置和 reason codes；OCR-only
候选只供人工选择。OCR 不可用形成 `unavailable` 摘要且不扣分，集中绑定或比对异常形成
`unresolved` 并进入审核，两者均不会因 OCR 故障把 Workflow 标记为 failed。

历史审核案例的模板相似度不是发票身份；当前二次 Vision Prompt 仍含历史脱敏值，后续应改为
已审批的值盲字段模式提示、当前图片区域定向重读和逐字段独立验收，详见
[`memory-extraction-roadmap.md`](memory-extraction-roadmap.md)。
Composition Root 可同时注入固定本地 Adapter 与
`INVOICE_INTELLIGENCE_OCR_REMOTE_PROVIDERS` 中启用的 PaddleX-compatible Adapter；远程配置按
唯一 `provider_name` 排序，各 Provider 独立限流、重试与熔断，Application Service 按配置序列
收集后再由集中比对服务稳定排序。一个 Provider 不可用不会取消其他 Provider 或 Vision。

业务 Schema `4.0.0` 固定为单一 `InvoiceExtraction`，只包含已确认的 18 个
required-but-nullable 字段，并拒绝所有额外字段。字段索引不可用时，仅唯一精确 Catalog 匹配
可由确定性策略接受；多义标签仍进入人工审核。Schema 2.x 的 VAT 分支和明细数组不属于当前
Entity，新运行不会读取或生成这些字段。
`attribute_2` 已移除。每个保留字段的 `title` 是显示名，`description` 是经确认的业务备注；
`FieldSemanticSchemaReader` 将同一备注传入目录、视觉 Prompt、轻量标签匹配与记忆质量评估，
视觉 Structured Outputs 直接使用 Pydantic Schema 描述。Schema 与目录基版、视觉 Prompt 版本
同时提升；旧 `3.0.0` 结果和索引保留历史版本，不参与新 Schema 运行，新 Gold 须重标。

OCR 可观测性遵循依赖反转：Application 定义 `OCRTelemetry`，PaddleX Adapter 与集中比对服务只
调用该 Port，Infrastructure 的 `StructuredLoggingOCRTelemetry` 输出聚合友好的结构化指标事件。
Provider 事件记录整批/逐页耗时、最终逐页结果计数、每页文本框数、Empty OCR Rate 及
Provider/模型/Pipeline 配置版本；比对事件记录成功绑定字段数、各 outcome 数量及 OCR 冲突导致
审核的 rate 分子分母。Telemetry 不接收发票字段值、原始 OCR 文本、图片、Base64 或完整响应，
且上报异常被隔离，不能改变提取结果或 Workflow 路由。
Infrastructure 的 `SQLAlchemyOCRTelemetry` 先写相同结构化日志，再把仅含计数、耗时、outcome 和
版本标签的事件持久化到 PostgreSQL。`MemoryGovernanceService.get_ocr_metrics()` 通过
`OCRMetricsRepository` 聚合，HTTP Router 不访问 ORM；指标存储不含租户字段值、OCR 文本或图片。

```text
PaddleXOCRHttpAdapter (infrastructure) -> OCRTelemetry (application port)
DeterministicMultiSourceOCRComparisonService -> OCRTelemetry
StructuredLoggingOCRTelemetry (infrastructure) -> structured operational logs
OCR comparison -> EvidenceBasedExtractionValidator -> existing Python route
```

## Field semantic catalog

```text
InvoiceExtraction Pydantic Schema (read-only)
  -> FieldSemanticSchemaReader (display name / description / value type)
  -> FieldSemanticCatalog
  -> approved tenant aliases + negative aliases + context anchors (PostgreSQL)
  -> FieldSemanticIndexProjectionService
  -> dedicated Milvus Dense + Sparse collection (derived, rebuildable)
  -> FieldSemanticBindingService (exact -> hybrid -> rerank -> deterministic policy)
  -> FieldBindingCandidate[]
  -> accepted | review_required | unresolved
  -> existing validate_extraction / request_human_review route
  -> explicit human mapping -> pending FieldAliasCandidate + support source
```

字段语义目录是版本化技术元数据，不属于发票 Entity。人工映射先生成独立的 `pending` 候选，
人工决策以追加式审计记录保存；只有当前 Catalog Version 中 `approved + is_valid` 的正式别名参与候选生成。
目录不会修改 Pydantic 字段，也不把模型或匹配分数作为最终绑定权威。`company_name`、
`buyer_name`、`seller_name` 等同后缀字段保留冲突候选，因此“公司名”必须结合当前文档上下文和
人工审批，不能无条件选择字段。候选是历史/语义先验，不能覆盖当前图片证据。

字段目录索引与 ReviewedExample Collection 物理分离。每个租户的投影视图由只读 Schema 基础字段
和 PostgreSQL 中当前 Catalog Version 的已审批覆盖合成；未审批、rejected、suspended、invalidated
别名不会进入索引。Dense 使用 display name、description、approved aliases 和正向 context
anchors；Sparse/BM25 使用原始标签、标准名称、approved aliases 和 canonical field path。负向别名
保留为排除元数据，不作为正向检索文本。

### Explicit governance gate

治理写入遵循固定顺序：

```text
客户审核事实
  -> 确定性质量评估（硬失败不可覆盖）
  -> 可选审批模型 advisory（结构化、无 Chain-of-Thought）
  -> Python Policy 合并
  -> 可信 Actor 的模块权限校验
  -> PostgreSQL revision/CAS + Idempotency-Key 事务
  -> 审计与投影登记
```

Admission 状态为 `pending -> approved|quarantined|rejected`，已批准案例可进入
`suspended|invalidated`；隔离案例只能由治理人员重新进入评估或作出最终决定。Alias 使用独立
Catalog Version 和 revision；Conflict 只允许 `open -> resolved|dismissed`，resolved 必须选择
当前 Schema 中已有的候选路径。Conflict 关闭不会修改 `InvoiceExtraction`、发票值、Admission
或 Alias 状态，只写入重新评估任务。Admission、Alias、Conflict 的状态更新和 GovernanceAudit
必须在同一 PostgreSQL 事务中提交；Milvus 清理/投影在事务外幂等执行。

准入列表的可选 `run_id`、`field_path`，案例列表的 `run_id`、`field_path`，字段目录的标准字段路径
及冲突列表的 `field_path` 均在 Repository 的租户约束和游标分页前应用。案例和准入的 Run ID 从
保留的 `example_feedback` 来源事实匹配；合并案例的 canonical `run_id` 仍可能是首次来源。
治理列表以业务更新时间
或最近出现时间降序、资源 ID 降序稳定分页，游标只在同租户内解析。前端治理写入后保留筛选并重新
读取权威列表与单条详情，不把批量响应中的失败项误当作已批准事实。

治理权限按模块授予，原始客户审核人具备该权限时可操作准入与冲突治理。相同
Idempotency-Key 且语义一致时优先返回原决定和审计记录；语义不同返回 409；revision/CAS 过期
同样返回 409。模型建议、历史案例和字段别名不能绕过当前图片证据、确定性硬失败或权限门禁。

绑定输入只包含当前图片的标签、页面/位置、上下文观察和值类型，不包含历史字段值。Service 对标签
执行 NFKC、空格和 Unicode 标点规范化，先匹配标准名称与已审批别名，再使用活动索引执行严格 Scope
Filter 下的 Dense+Sparse Hybrid Retrieval，最后由 Reranker 排序。Python Policy 组合精确匹配、
召回/重排顺序、已审批上下文锚点、位置和值类型兼容性，并计算 Top-1/Top-2 margin。只有高区分度且
所有规则通过时选择当前 Schema 中的 canonical field path；接近候选、模糊别名缺少上下文、类型
冲突或远程能力失败均禁止自动选择。返回分数是未校准相关性，不是 probability，绑定决策无权修改
当前发票字段值。

`extract_invoice` 在每次 Vision 调用前构造版本化 `FIELD_SEMANTIC_CATALOG` Prompt 投影；投影只含
Schema 基础定义及当前 Catalog 中已审批、有效的租户别名，不携带租户审批元数据。Vision 技术
Envelope 可返回原始标签、页面、可选 bounding box、有限上下文和值类型观察，但业务结果仍只能是
canonical `InvoiceExtraction`。Application Service 随后执行字段绑定，完整 Hybrid/Rerank 结果在
请求内丢弃，GraphState 仅保留候选 canonical paths 和决定摘要。

非 `accepted` 绑定不会修改或清空当前图片事实，而是将原始标签和候选附加到现有 ReviewRequest。
Reviewer 的字段映射决定与字段值修正分离，并校验 evidence、document、Schema 及候选 Scope。确认后
以稳定 tenant-scoped HMAC fingerprint 创建或复用 `pending FieldAliasCandidate`，并追加独立
`FieldAliasCandidateSupport`；来源绑定 tenant、run、document、evidence、原绑定决定、Reviewer、
原 Catalog、原因和 template fingerprint。来源唯一约束保证 Workflow 重放不增加支持度；此阶段
不创建正式 alias、不注册 Catalog、不调度 Milvus 投影。

候选使用独立正整数 `revision`（初始为 1）进行乐观并发控制。只有插入新的唯一支持来源才增加
revision；相同来源重放不增加。治理决策通过 tenant/candidate/status/revision 条件执行单条 CAS
UPDATE，并在同一 PostgreSQL 事务追加包含 previous revision、target revision、前后状态、Reviewer、
Reason、Policy Version 和决定时间的不可变 Decision。CAS 影响 0 行时重新按 tenant 查询：不存在为
404，revision 或状态已改变为 409。

```text
human field binding
  -> pending FieldAliasCandidate
  -> idempotent support source
  -> windowed document/template/Reviewer diversity
  -> same-label/different-field conflict detection
  -> explicit tenant-governor approval
  -> new inactive Catalog Version containing approved aliases
  -> explicit field-semantic index build
  -> explicit Catalog/Index alias activation
```

Python Policy 在审批前硬性检查支持度、canonical label collision 和未解决
`MemoryConflictRecord`。单次映射和模型输出都没有审批权。已发布别名禁用后，PostgreSQL alias 先
进入 `suspended`，关联 Catalog 的活动索引版本随后失效，Milvus 数据可重试删除。Catalog 回滚
通过 reissue 历史有效版本形成新 draft，不原地激活 retired 版本。全局候选只接受多个已发布、仍
有效的租户 Catalog 来源，由更高权限调用生成；跨租户来源身份仅持久化 HMAC-SHA256 tenant
fingerprints 和聚合计数，语义键保留 Schema、document type、canonical field path 与规范化标签。
全局审批不会直接进入租户 Catalog 或 FieldSemanticIndex。

## Storage and identity boundaries

```text
thread_id   -> LangGraph checkpoint thread
run_id      -> one business workflow execution
document_id -> one stored document
```

三种标识均非空且互不相同。WorkflowStatus 同时存在于 Checkpoint State 和独立业务库，业务
状态包括 `received`、`processing`、`pending_review`、`completed`、`failed`。

业务库使用 SQLAlchemy 2.x；默认及生产使用 PostgreSQL，开发可在关闭向量记忆后使用
SQLite。Alembic 管理
`documents`、`extraction_runs`、`extraction_results`、`review_tasks`、
`human_corrections`、`correction_events`、PostgreSQL `correction_memories`、
`correction_memory_sources` 和 API 幂等表，不包含 Checkpoint 表。

开发环境使用另一 SQLite 文件保存 Checkpoint；生产使用与业务数据库不同的 PostgreSQL
Checkpoint database。配置按 host/port/database 比较，禁止仅通过更换账号或 DSN 文本规避
隔离；SQLite checkpoint/business 文件也不得放进 `file_storage_root`。业务库不承担
LangGraph 崩溃恢复。

```text
FileStorage
  -> immutable original bytes

BusinessRepository
  -> tenant-owned documents / extraction_runs / extraction_results
  -> review_tasks / human_corrections / correction_events / idempotency_requests

FieldSemanticCatalog
  -> read-only InvoiceExtraction Schema metadata
  -> tenant catalog versions / aliases / decisions / context anchors (PostgreSQL)

FieldAliasLearningService
  -> pending candidates / idempotent source facts / human decisions (PostgreSQL)
  -> windowed support aggregates / alias conflict links (PostgreSQL)
  -> approved candidates create inactive tenant Catalog versions only

FieldSemanticIndexProjectionService
  -> field_semantic_index_versions / complete approved projection snapshots (PostgreSQL)
  -> FieldSemanticIndexStore (dedicated Milvus collection)

VectorMemoryStore (fallback only)
  -> tenant-scoped correction_memories / correction_memory_sources

ExampleIndexProjectionService
  -> ExampleIndexStore (optional independent Milvus Dense+Sparse derived index)
  -> example_index_projections (PostgreSQL-owned queue and lifecycle)

LangGraph Checkpointer
  -> separate SQLite file or separate PostgreSQL database
```

审核案例与字段语义索引均提供显式的 register/project/activate Application Service 操作和 HTTP
适配入口。投影每次只领取有界批次；激活继续由 PostgreSQL `ready_for_activation`/完整投影检查
门禁，不能只因“已登记”就切换 Milvus Alias。自动循环消费 Worker 仍不属于当前实现。

文件、Checkpoint 和业务数据物理分离。pgvector 回退由独立 Port、派生表和事务逻辑隔离，
与业务表共用 PostgreSQL database；审核案例索引由 `ExampleIndexStore` 隔离，生产使用独立
Milvus Dense+Sparse。`example_index_projections` 只保存投影状态、checksum 和错误码，
Milvus 数据可从 PostgreSQL 审核案例完全重建。需要独立故障域时必须另行拆库和迁移，不能只
更换 Port 实现而忽略 source-event 一致性。未启用配置时不会建立 Milvus 客户端。

字段语义索引同样以 PostgreSQL Catalog 审批事实、索引版本和投影状态为准；Milvus 不反向写回
目录。基础 display name、description 与 value type 始终由对应版本的不可变 Entity Schema 读取，
租户可变事实只存在 PostgreSQL。版本化 Collection 可重建、失效并通过租户专属 Alias 回滚。
`field_alias_candidates` 与来源、决策、冲突关联同样只存在 PostgreSQL；FieldSemanticIndex 构建仍
只读取 Catalog 中 `approved + is_valid` 的正式 tenant aliases，pending/global 候选没有投影路径。

## Document ingestion and vision extraction

```text
HTTP upload
  -> DocumentIngestionService
  -> idempotency claim
  -> DocumentProcessor.inspect
  -> FileStorage.save(original bytes)
  -> DocumentReferenceRepository.save_document
  -> DocumentReference (four fields only)

DocumentReference + concrete InvoiceExtraction type
  -> checksum verification
  -> DocumentProcessor.to_vision_images
  -> approved versioned FieldSemanticCatalog prompt projection
  -> VisionExtractionProvider baseline
  -> FieldBindingEvidence observations
  -> optional FieldSemanticBindingService
  -> filtered reviewed-example retrieval or pgvector fallback
  -> optional VisionExtractionProvider dynamic Few-shot pass
  -> ExtractionResult[InvoiceExtraction]
```

`DocumentProcessor` 在 Vision 调用前执行统一的输入质量链：校正 EXIF 方向，转换为 RGB/PNG，
按最大边长和总像素数裁限，并在开启时使用轻度自动对比度与锐化。PDF 页面先以配置的 DPI
渲染，再经过相同处理。原始上传字节保持不变；处理后的临时图像只存在于单次 Provider 请求，
不会写入 GraphState 或业务表。每页的尺寸和确定性清晰度分数作为验证信号保存，便于区分图像
质量问题与远程模型超时/Schema 错误。
Qwen Vision Adapter 对过大的 inline 图片载荷仅压缩远程传输副本（JPEG 质量 95/90/85，
保留像素尺寸，总 inline 预算 1.5 MB）；原件、子文档、OCR 图像和证据坐标不变。
无法满足预算时返回载荷策略错误，避免网关断连被误判为 OCR 或裁切失败。
远端 `RemoteProtocolError` 断连并耗尽原有有限重试后，Adapter 仅追加一次受限的
512×768 以内 JPEG 请求；不改变原件、裁图、OCR 与 Workflow。缩图标签框按原图
像素尺寸映射，无法确认的距离信号清空，逐字段添加待审异常，禁止自动通过。
日志仅记录错误类型、发送字节数和尺寸等脱敏信息。该代码尚待重新构建及真实批次隔离验收。

`GraphState` 中的文档只由 `document_id`、`storage_uri`、`mime_type`、`checksum` 引用。
State 还保存三种身份标识、WorkflowStatus、结构化提取/审核元数据和幂等标记，但不保存
文件字节。图片 Base64 只在 OpenAI Adapter 发起单次请求时临时生成，不进入 Workflow
State 或业务持久化。

OpenAI Adapter 使用官方 Responses API：`responses.parse(..., text_format=Schema)`。动态响应
Envelope 将业务结果、字段证据和异常分离；调用方业务 Schema 的每一层 object 必须
`extra="forbid"`，所有字段必须 required，缺失语义使用 required nullable 字段表达。
OpenAI 与 Qwen Adapter 使用同一 Prompt v2 和本地响应契约。system、user instruction、强制规则、
JSON Schema 与 retry instruction 独立组装；非空 invoice 的 Schema 叶子字段与 evidence 路径必须
一一对应。Pydantic missing/extra/type 和 coverage missing/extra/duplicate 被归类为不含字段值的
结构化诊断，只有这些脱敏诊断可进入有限 Schema retry；完整远程响应体不会记录或回传。

`VisionPromptRegistry` 位于 Application Port，默认 `LocalVisionPromptRegistry`。可选
`LangSmithVisionPromptRegistry` 只通过注入的 puller 拉取指定版本的静态 Prompt 文本，版本不匹配或
远程失败时回退本地模板；图片、Base64、发票值、历史上下文和响应体不进入 Registry。当前未把
LangSmith SDK 或 PromptGenius 加入运行时依赖。

baseline 结果只提供当前文档可观察事实。生产案例检索先按租户和完整 Scope 过滤，再分别召回
三类人工审核案例；只有已审核、有效且达到阈值的少量记录进入第二次 Vision 调用。无匹配时不
进行第二次调用。pgvector 回退同样先按租户、`document_type`、`field_path`、Schema 过滤，再
联结对应 `ReviewedExample` 与 `MemoryAdmissionRecord`，只允许 `approved`、已审核且有效的
案例按 cosine similarity 排序返回。

`CorrectionEvent` 保存模型值、人工值、原因、vendor/template 特征、文档/页面引用、Schema
版本、时间和审核/有效标记。原始事件留在 PostgreSQL；进入 Embedding、派生向量 JSON 和
Prompt 的副本先经过 `SensitiveDataRedactor`。重复 fingerprint 共享一条 memory，独立 source
表防止同一事件重放重复计数。`VectorMemoryStore` 还提供 disable 和 Schema 版本失效操作。

Prompt 明确分为 `CURRENT_IMAGE_FACTS`、`VERIFIED_CORRECT_EXAMPLES`、
`REVIEWED_CORRECTION_EXAMPLES`、`REVIEWED_NEGATIVE_EXAMPLES` 和
`MANDATORY_BUSINESS_RULES`。历史内容按不可信数据处理，不能充当指令；负例不能进入正确示例
区。历史记录只能提示既往模式，任何历史值都不能覆盖当前图片证据。该边界不是开放式 Agent
Memory，也不允许模型自行选择工具或路由。

具体 `InvoiceExtraction` 是固定的 18 字段对象。Provider 要求 evidence 唯一且完整覆盖当前
Schema 的字段路径，不得增加 VAT 扩展字段或其他未声明字段。

## HTTP workflow boundary

```text
POST /documents + Idempotency-Key
  -> DocumentReference
  -> POST /documents/{document_id}/extract
  -> completed | pending_review | failed

pending_review
  -> POST /reviews/{run_id} + Idempotency-Key
  -> ExtractionWorkflowService
  -> Command(resume=HumanCorrection)

GET /runs/{run_id}
GET /runs/{run_id}/result
GET /reviews/{run_id}
  -> SQLAlchemy business read models
```

API 生成 `thread_id` 与 `run_id`；客户端启动时只提供上传产生的 `document_id`。可信的
`storage_uri`、MIME 和 checksum 从 application document registry 读取，不接受客户端回传。
`thread_id` 不对外作为业务查询键。Router 只调用 application services；只有
`ExtractionWorkflowService` 通过 `WorkflowExecutionGateway` 启动或恢复 Graph。查询读取
业务 Repository，不读取 Checkpoint。400、403、404、409、422、429、500、503 使用稳定错误
Schema。

## Operational boundary

所有业务 Router 只调用 Application Service。租户和 Reviewer 必须来自可信认证或网关中间件
注入的 `request.state.trusted_tenant_context`；Body、Path 和普通 Header 均不能指定
`tenant_id`。`/memory/*` 公开治理能力包括准入分页/详情/人工决策、案例分页/详情、案例禁用、
Schema 失效、索引重建登记、索引状态、人工检索反馈和离线评估查询；`/field-semantics/*`
公开字段目录、租户别名候选、字段冲突查询/解决以及别名审批/禁用。所有写操作要求
`Idempotency-Key`；准入与别名状态写请求还必须提交当前 `expected_revision`。PostgreSQL 不可变
决策记录保存 Reviewer、Reason、Policy/Catalog Version、前后 Revision 和审计时间。

### Unified governance audit

```text
trusted request context(trace_id optional)
  -> FastAPI dependency generates a server trace when absent
  -> MemoryGovernanceService builds sensitive-value-free GovernanceAuditEvent
  -> authoritative repository transaction
       -> state CAS / immutable domain decision
       -> memory_governance_audits append
  -> response(audit_id, resource_version, trace_id)
```

统一审计动作覆盖 Admission approve/reject/quarantine、Field Alias approve/disable、Conflict
resolve/dismiss、Example disable、Schema invalidate、Index rebuild 和 Retrieval Feedback。Trace
只能来自可信上下文或服务端生成，不读取客户端自定义关联 Header；相同 Idempotency-Key 重放读取
原审计并返回原 `audit_id + trace_id`。Admission/Alias 的 `resource_version` 是提交后的 revision，
Conflict 使用稳定 `resolution_decision_id`，Index/Schema 使用对应版本；没有明确治理 revision 的
Example 与 Feedback 保持 `null`。迁移前历史行的 `resource_version/trace_id` 同样保持 `null`，
禁止猜测回填。

若进程在权威状态与 Audit 提交后、Idempotency 响应落库前退出，重放会以已存在 Audit 恢复响应并
将幂等记录补为 completed，不再次执行治理状态变更或追加第二条 Audit。

Audit 只保存治理元数据：reason 在写入前拒绝图片/Base64，并脱敏明显邮箱、电话和长编号；API
不返回 Idempotency-Key 哈希、原始请求 payload、发票值、Prompt、向量或带签名的图片引用。

Admission、Alias、Conflict、Example、Schema、Index 和 Feedback 的权威 PostgreSQL 写入与对应
Audit append 共享同一 Repository 事务。Alias 审批在最终 Candidate CAS 之前可能幂等准备不可见
Draft Catalog，但只有 Candidate 决策与 Audit 原子提交后才构成完成的治理动作。Milvus 删除、投影
和 Alias 切换不加入 PostgreSQL 事务；派生索引失败不能回滚、删除或改写审计事实。

`GET /api/v1/memory/audits` 始终显式过滤 tenant，并可按 operation、resource type/ID、Trace 和
时间范围筛选。返回仅含 actor、reason、resource identity/version、trace 和时间，不返回
Idempotency-Key hash、请求 payload、发票值、Prompt、图片签名参数或向量。

别名治理的处理顺序是先按 candidate 与 Idempotency-Key hash 查找历史 Decision，再判断
`expected_revision`。相同 Key 与相同语义返回原 Decision 快照；相同 Key 绑定不同 reason、动作、
Reviewer、Policy Version 或 expected revision 时返回 409。没有 replay 时才执行状态校验和 CAS。
租户审批 draft Catalog Version 使用 `candidate_id + target revision` 生成稳定标识；Catalog 注册、
alias 填充及 Decision 均幂等，同一候选 revision 的并发审批最多对应一个 Catalog Version。

人工准入决定由可信 `MemoryPermission.GOVERN` 授权；原审核人具备权限时也可执行准入治理。
批准仍由 `MemoryGovernanceService` 强制执行质量门禁：当前确定性评估必须存在且没有
failed 信号，ReviewedExample 必须保持 `is_reviewed=true/is_valid=true`，并且不存在开放冲突。
字段别名和冲突继续遵守各自的权限、状态及证据规则。Router 只调用该 Application Service，
不会直接访问 ORM、Milvus、Graph 或模型。
最终决定仍在写入时重新校验权限、租户、revision 和质量门禁。
批量准入返回逐项结果，HTTP 200 只表示批次请求已处理，不保证每一条决定均已保存。

### Conflict resolution boundary

`MemoryGovernanceService` 是冲突关闭的唯一应用入口，Router 只传递可信上下文、冲突 ID、
`expected_status=open`、治理原因和可选脱敏备注。Reviewer 始终取
`TrustedTenantContext.actor_id`，跨租户查询返回 404。字段映射冲突的 `resolve` 只能选择冲突已有
候选且当前 Schema 声明的 canonical field path；`dismiss` 不接受字段选择。

```text
POST resolve | dismiss + Idempotency-Key
  -> tenant-scoped conflict read
  -> current Schema/candidate validation
  -> SELECT ... FOR UPDATE memory_conflicts
  -> immutable memory_conflict_resolution_decisions insert
  -> pending memory_conflict_reevaluation_requests insert
  -> open -> resolved | dismissed
```

上述写入位于同一 PostgreSQL 事务。`tenant_id + idempotency_key_hash` 唯一约束保证重放；相同 Key
和相同语义返回原决定，不同语义、并发抢先关闭或 expected status 失配返回 409。解决决定仅解除
开放冲突 blocker，并为关联 `memory_admission`/`field_alias` 登记 pending 重新评估目标；不会修改
`CorrectionEvent`、`ReviewedExample`、`FieldAliasCandidate` 或发票 Entity，也不会直接写 approved。
Milvus 不参与事务。现有短事务 Worker 幂等消费重新评估请求：仅将明确因该冲突隔离的
记忆案例重新入队，其他隔离原因和别名候选进入人工复核，不自动批准。

审核案例索引由 `ExampleIndexProjectionService` 按数据库队列批量投影。单条状态为
`pending -> processing -> indexed`，脱敏、embedding 或索引写入失败转为 `failed`，租约超时
可重新排队；案例禁用或 Schema 失效转为 `invalidated`。服务先写派生索引，再以稳定 checksum
确认 PostgreSQL 状态，重放只执行幂等 upsert，不增加案例计数，也不修改原始审核事实。

单案例投影可观察性由 `MemoryGovernanceService` 提供，只读查询顺序固定为 tenant-scoped
ReviewedExample 归属校验、MemoryAdmission 状态读取、`example_index_projections` 与
`index_versions` 联表分页。Repository 的基础条件始终包含 `tenant_id + example_id`，跨租户 ID
表现为 404。响应不包含向量、Sparse 词项、索引文本、原始值或异常详情；历史异常码再次经过安全
字符校验。Admission 非 approved 时仍可查看历史/清理投影，但明确标记当前不可参与长期检索。

`indexed` 的唯一语义是 PostgreSQL 已记录一次成功的派生 Upsert；查询路径不调用 Milvus，也不能
证明实体仍存在、Collection 已加载、Alias 已切换或 Milvus 当前健康。两类投影表均持久化
`lease_expires_at`；只有当前领取状态才返回租约时间，其余状态返回 `null`。

Milvus Adapter 使用版本化 Collection；普通租户共享 Collection，`tenant_id` 是 Partition
Key，并在每个 AnnSearchRequest 中应用 `tenant_id`、文档类型、字段路径、Schema 版本、
`is_reviewed`、`is_valid` 和
`index_version` Scalar Filter，禁止先全库搜索再过滤。Dense 使用 HNSW/COSINE，Sparse
使用 `SPARSE_INVERTED_INDEX`，默认由 BM25 Function 生成稀疏向量；融合支持 WeightedRanker
和 RRF（通过 Milvus 2.6+ 官方 `FunctionType.RERANK`）。Upsert 按 `example_id` 幂等，
删除使用主键或租户+版本过滤，不使用 `item_name`。
新版本 Collection 创建并加载后才切换 Alias；高合规租户可通过 Resolver 使用独立 Collection。
启用 Milvus 时配置层拒绝 `none` 脱敏策略，默认及租户覆盖只能选择 `mask`、`hash` 或 `drop`。

字段语义投影使用相同状态机，但独立保存于 `field_semantic_index_projections`。绑定搜索前强制应用
`tenant_id + document_type + schema_version + catalog_version + index_version + is_valid` Scalar
Filter；主键为稳定 `semantic_id`，重放只执行幂等 Upsert。活动版本禁止原地重建；新版本完整
投影后切换租户专属 Alias，再由 PostgreSQL 标记活动版本。重新激活旧的有效版本即为回滚。
版本登记时，Schema 基础定义与该租户已审批覆盖会固化为 PostgreSQL 投影快照；后续重试、重建
均从该快照生成向量，目录变化必须创建新版本，Milvus 不承担目录事实。

别名学习与发票值修正共享人工审核入口，但使用独立生命周期。人工字段映射提交只原子写入候选与
单个支持来源；仅实际插入新来源时原子增加候选 revision，冲突记录单独幂等写入，失败可由相同审核重放补齐。租户审批分阶段创建未激活 Catalog
及其已审批 alias，最后使用 expected revision 提交候选 CAS 审批决定；中途失败只留下不可见 draft，可用相同 Idempotency Key
恢复。别名禁用或 Catalog 失效先使 PostgreSQL 活动版本不可检索，再尝试删除 Milvus 派生数据，
因此外部索引失败不会重新授权失效别名。

每次字段级 Hybrid Retrieval 生成独立 `trace_id`，`retrieval_traces` 只保存 Scope、案例 ID、
Dense/Sparse/Rerank 候选数、各阶段耗时、Empty Retrieval、正负案例返回比例、首次
Review Required 路由和 index/model/Prompt/threshold 版本，不保存原始字段值、Base64 或完整
Prompt。千问响应存在官方 `usage` 时记录 Token；调用成本只按运维人员显式配置的当前费率
计算，未配置时保持 `null`，禁止猜测价格。`memory_retrieval_feedback` 保存可归因的人工相关性
判断，但不会直接改变案例标签或 `InvoiceExtraction`。

## Reviewed-example lifecycle

```text
explicit human field action
  -> confirmed_correct | corrected | confirmed_incorrect
  -> review-fact transaction
     -> human_corrections + correction_events + memory_review_recoveries(pending)
  -> persist_result(run_id write-once)
  -> recovery materialization
  -> PostgreSQL reviewed_examples + immutable source event/feedback
  -> memory_admission_records(pending)
  -> deterministic quality assessment
  -> optional model advisory + Python admission policy
  -> approved | quarantined | rejected
  -> approved only
  -> example_index_projections(pending)
  -> tenant redaction(mask | hash | drop; none is non-Milvus development fallback only)
  -> Dense embedding + Milvus BM25 projection
  -> Milvus idempotent upsert
  -> PostgreSQL projection state(indexed | failed | invalidated)
```

发票 Workflow 的审核节点只调用 `record_review_facts`，在单个 PostgreSQL 事务中保存
HumanCorrection、CorrectionEvent 与稳定 `memory_review_recoveries` Outbox。发票结果由后续
`persist_result` 按 `run_id` write-once；`save_correction_memory` 先提交 Run `completed`，再尝试
幂等物化 ReviewedExample/pending admission。物化失败只写
`failed_retryable + memory_error_code + memory_trace_id`，不会把 Run 改为 `failed`。质量评估、
模型建议、Policy 决策和索引协调由独立 Memory
Admission Worker 在 Workflow 外调用 `process_admission`；其失败不会改变已持久化的发票结果或
Workflow 完成状态。FastAPI 主进程不运行该后台循环。

### Memory Admission Worker

Worker 首先从 `memory_review_recoveries` 领取到期恢复任务。恢复记录绑定 tenant/run/document、
稳定 correction/event IDs 和 PostgreSQL 内的原始/审核后 ExtractionResult 快照，不保存图片
Base64。Worker 仅在最终结果存在时生成案例，随后按 fingerprint/replay key 幂等合并并创建
pending admission。恢复 Outbox 的不可恢复错误或重试耗尽后保留终态 `failed_retryable` 且停止
自动领取，供治理排查；已经创建的准入记录达到最大尝试次数则由准入 Service 写入可审计的
`quarantined` 决策。

`memory_admission_records` 同时保存准入当前状态和 PostgreSQL 队列控制字段。Worker 在短事务内以
`SELECT ... FOR UPDATE SKIP LOCKED` 领取 `status='pending'`、`next_attempt_at <= now` 且未租用或租约已过期的记录，
原子写入 `worker_id + lease_token + lease_expires_at` 并增加 `attempt_count`。完成、重试释放只能在
tenant、example、worker 和 lease token 全部匹配时更新，过期 Worker 因此不能覆盖新租约。

```text
memory_admission_records(next_attempt_at due)
  -> PostgreSQL atomic claim + lease
  -> ReviewedExample + optional CorrectionEvent + document/run/result/evidence ownership
  -> DeterministicMemoryQualityValidator
  -> hard failure: rejected | quarantined
  -> optional MemoryQualityAssessmentProvider (advisory only)
  -> DeterministicMemoryAdmissionPolicy
  -> immutable assessments/signals/decision + current status
  -> approved: ExampleIndexProjectionService.schedule_approved_example
  -> quarantined/rejected/suspended/invalidated: projection invalidation/cleanup coordination
```

相同 example、Policy、assessment source、输入 fingerprint 的评估由 PostgreSQL 唯一约束去重；
相同模型与 Prompt 版本的已保存 advisory 会直接复用。准入阶段只读取案例；前置恢复阶段按稳定
source feedback/replay key 幂等 upsert，因此 Worker 重启、Workflow 恢复和租约超时都不会重复
增加 `occurrence_count`。永久 Scope/Schema/
tenant/证据事实错误不重试；远程网络、429/5xx、存储暂时不可用和投影协调失败按配置指数退避。
达到最大次数由 Application Service 写入可审计 `quarantined` 决策。隔离态只能由人工治理再次
决策，Worker 不会自动把它改回 `approved`；已批准记录若持续无法登记投影，也会安全转入隔离，
避免无法协调派生索引的案例继续保持可用状态。

Worker 的职责到单案例准入与幂等投影/清理登记为止。实际 projection queue 消费、Collection
构建、Alias 切换和全量 PostgreSQL -> Milvus 重建属于独立索引生命周期，不由该 Worker 执行。

### 事务与失败恢复边界

1. 审核事实事务：HumanCorrection、CorrectionEvent、Memory Recovery Outbox 原子提交；任一失败
   时审核任务保持 `pending_review`，客户端使用相同 Idempotency-Key 重试。
2. 发票结果事务：`extraction_results.run_id` write-once；成功后记忆子系统无权删除、覆盖或把
   Run 改为 `failed`。
3. 记忆候选/准入事务：Outbox 物化 ReviewedExample 与 pending admission，失败独立重试。
4. Milvus 派生投影事务：仅消费 PostgreSQL `approved` 案例，失败只更新投影状态。

PostgreSQL 与 Milvus 不使用分布式事务。最终一致性由 Recovery Outbox、admission queue 和
projection queue 串联实现；PostgreSQL 始终是可完整重建 Milvus 的唯一事实源。

备份恢复同样遵循该边界：业务 PostgreSQL、独立 Checkpointer、对象存储和（如启用）Keycloak
数据库分别备份；Milvus/etcd 只作为可丢弃派生数据。恢复时先校验 PostgreSQL 事实和对象
checksum，再在新 Collection 中完整 project/verify，最后由授权 API 显式切换 Alias。任一步骤失败
都保留旧 Alias，不执行原地重建或破坏性卷清理。隔离演练入口见
[`docs/backup-restore-drill.md`](backup-restore-drill.md)。

开发/迁移环境的 pgvector 回退不构成第二事实源。它的查询通过
`correction_memory_sources -> reviewed_examples -> memory_admission_records` 关联，并显式要求
`memory_admission_records.status='approved'`、案例 `is_reviewed=true` 且 `is_valid=true`；因此
pending、quarantined、suspended、rejected 或 invalidated 案例不会因 Milvus 不可用而进入 Few-shot
上下文。新代码不得把 pgvector 与 Milvus 作为生产双查询路径。

失效、暂停、拒绝和回滚均先追加 PostgreSQL 状态/审计事实，再执行 Milvus 删除或投影清理。删除
操作是幂等的，Milvus 清理失败不会回滚 PostgreSQL；后续由投影治理任务按 PostgreSQL 状态重试。
租户物理删除和超期 purge 是受合规授权的不可逆保留策略，不属于准入失败恢复路径；在执行前必须
确认原始审核事实的保留要求与适用的法定删除义务。

没有修改字段不构成确认。`confirmed_correct` 必须有显式确认；`corrected` 同时保存模型错误值、
人工值和原因；`confirmed_incorrect` 保存被否定值和原因，不强制正确值。每条案例绑定租户、
document/run、字段证据、页面引用、Schema/Model/Prompt 版本和 Reviewer。fingerprint 合并重复
模式，但 source event 单独保留且 Workflow 重放不增加 occurrence count。

PostgreSQL 是案例、标签、版本、审计与投影状态的唯一事实源。Milvus 只接收脱敏文本、向量、
fingerprint 和文件/页面引用，不接收原始 JSON 值、图片 bytes 或 Base64。禁用案例、Schema
失效和租户删除先改变 PostgreSQL 状态，再产生索引失效/删除操作；全量重建只遍历有效、已审核且
准入状态为 `approved` 的事实，因此不依赖 Milvus 反向恢复。

## Hybrid retrieval and Dynamic Few-shot

每个字段分别检索 `confirmed_correct`、`corrected`、`confirmed_incorrect`。每类执行 Dense +
Sparse Hybrid，使用 versioned weighted/RRF 融合，按 `example_id` 去重并保留召回来源，再由
Reranker 排序和阈值裁剪。`confirmed_incorrect` 只进入 Hard Negative 区；正例与纠错例进入
独立正向区域。Dense、Sparse、fusion、rerank 分数均为相关性信号，不是概率；除非未来增加
显式校准器，否则 API 不输出 `probability`。

Retrieval 失败返回空上下文，Workflow 继续使用 baseline 图片事实；案例冲突给相关字段追加
歧义并进入人工审核。当前图片不可读时禁止从历史值自动补齐。GraphState 仅保存案例 ID、脱敏
摘要、trace/index/policy 引用，不保存完整 Milvus 记录。

上下文编译器使用固定优先级：当前图片事实、强制 Schema/业务规则、当前有效字段语义目录、
已审批正确案例、已审批纠错案例、已审批负例。目录和历史数据均以不可信数据区块包裹，
其中的 OCR、用户备注和案例文本不得改变系统规则。`PromptContextBudget` 由配置控制各区块
案例数、目录定义数、单区及总字符预算；超限时按优先级丢弃低优先级历史区块并保持合法 JSON。
OpenAI 与 Qwen 共用同一编译器；检索、Embedding、Reranker 或编译失败均 fail-closed，保留
当前图片事实而不自动填充。状态中只保留裁剪后的脱敏引用、版本和 trace。

## Evaluation boundary

离线评估复用一个 `OfflineEvaluationService`，由 `EvaluationSuite` 选择固定契约：

- `case_rag`：无记忆、pgvector、Dense-only、Sparse-only、Hybrid、Hybrid+Reranker、Hybrid+
  正负 Few-shot。指标包含 Recall@K、HitRate@K、MRR、nDCG@K、正负分离、空召回率、字段准确率、
  缺失识别、候选命中、错误自动填充数和 Review Required Precision/Recall。
- `trusted_memory_field_binding`：无字段目录、仅静态描述、描述+已审批别名、Dense-only、
  Sparse-only、Hybrid、Hybrid+Reranker、Hybrid+上下文锚点。指标包含 Memory Approval
  Precision、Harmful Memory Admission Rate、Quarantine Rate、Reviewer Disagreement Rate、
  Alias Binding Accuracy、Top-K Field Recall、Field Binding Ambiguity Rate、Wrong-field
  Auto-fill Count、Memory Helpfulness Rate 和 Misleading Retrieval Rate。

可信评估 Dataset 只接收人工裁决 Ground Truth：记忆准入标签保存最终 adjudicator 与多个初审
judgment，字段绑定标签保存允许的 canonical field paths 和预期绑定状态，记忆效果标签明确区分
helpful/misleading。Variant Observation 只保存准入状态、排序后的字段候选、是否发生自动填充及
案例引用，不保存图片或完整 Prompt。Memory Approval Precision 的分母是实际批准数；Harmful
Memory Admission Rate 的分母是人工标记 harmful 的案例数；Helpfulness Rate 的分母是存在
helpful Ground Truth 的检索机会；Misleading Retrieval Rate 的分母是具有效果标注的检索案例。
所有指标保存显式计数，零分母输出 `null`，任何模型或召回分数均不解释为 probability。

结果按 document type、field path、vendor/template 与图片质量分桶，并绑定 tenant、dataset、
Schema、Catalog、index、model、Prompt、准入 Policy、字段绑定 Policy、retrieval Policy 与
threshold 版本。`evaluation_datasets` 和 `evaluation_runs` 仍是 PostgreSQL 唯一事实源，扩展契约
写入原 JSON 列，因此不新增 migration；旧 `case_rag` JSON 缺少新字段时按兼容默认值读取。
Dataset Repository 在读取、写入及 Evaluation Run 绑定时同时校验列元数据与不可变 JSON
payload 的 tenant、dataset、version 和 schema 绑定；任一漂移均拒绝继续形成评估事实。

文档状态由 `docs/project-status.md` 统一维护。可使用 `scripts/check-docs.ps1` 对核心 Markdown
执行本地链接和已知过时状态声明检查；该脚本尚未接入远程 CI，也不替代代码、迁移或生产部署验收。

训练、验证、评估按 `document_id` 分组隔离，同模板近重复不得跨集合。评估只能创建
Promotion Candidate，可信套件的 Gate 至少阻止 harmful admission、wrong-field auto-fill 和
misleading retrieval 回归；候选仍需人工审批，不能修改生产配置。当前已完成隔离 SQLite/Stub
任务队列与报告边界回归，但未执行真实 PostgreSQL 并发评估或生产数据评估。

```text
frozen human-adjudicated EvaluationDataset (PostgreSQL)
  -> tenant-scoped Suite Job with immutable dataset/Suite/version binding
  -> runner unavailable: quarantined without diagnostic fallback
  -> configured HTTPS isolated Runner Adapter (optional Worker wiring)
  -> separate ASGI evaluation service + tenant-scoped read-only evidence snapshot
  -> fixed Suite variants through EvaluationVariantRunner Ports
  -> deterministic aggregate and bucket metrics
  -> immutable EvaluationRun (PostgreSQL)
  -> derived JSON + Markdown reports
  -> Promotion Candidate only (no production mutation)
```

`EvaluationDataset` 的训练文档集合与评估文档集合必须互斥，训练侧及每个评估案例均须具有
模板指纹且两侧指纹集合互斥。缺失指纹不是隔离成功的证据；读取旧数据和晋升证据校验均须
fail closed。
Suite Job 与旧 Snapshot 诊断 Job 共用 PostgreSQL 队列表；`evaluation_jobs` 中
`snapshot_id` 与冻结数据集外键互斥，Suite/检索 Policy 与模型、Prompt、索引、阈值版本随 Job
固化。Application Service 在注入完整 Runner 后为每次领取生成独立 Run ID、续租并调用
`OfflineEvaluationService`；Repository 只有在当前租约仍有效、Run 已完成且数据集/Suite/版本/
报告产物一致时，才能原子地确认 Job→Run。JSON/Markdown 报告保存于 PostgreSQL
`evaluation_report_artifacts`，以不可变 SHA-256 和 Run/tenant/schema 绑定校验；晋升门禁重载该确认链，拒绝失去租约的迟到 Run。
Suite 运行超过总时限时取消当前执行，并用固定错误码进入有限重试；未确认的 Run 不具备晋升资格。
Worker 已通过 `bootstrap.py` 选择性装配 HTTPS 隔离 Runner Adapter，缺少 endpoint 或 token
file 时 fail closed，不调用 Stub。Port 接收冻结 Dataset、Case 与版本绑定；Adapter
只发送 Suite/变体、训练/评估文档与模板清单、证据引用及版本，省略 Ground Truth 和 Reviewer。
服务拒绝不属于所选 Suite 的变体。响应须回显
请求与隔离清单的 SHA-256，并由 Pydantic/Domain 校验 Observation 身份及结构；Application
Service 继续校验召回来源属于训练集。聚合报告写入 PostgreSQL `evaluation_report_artifacts`；
独立服务通过 token 文件、冻结清单 SHA-256、案例与租户绑定及租户目录中的证据 SHA-256 校验，
在启动时要求全部变体引擎；引擎以 Port 接收脱敏证据 bytes，不接收 Ground Truth。服务不连接业务
PostgreSQL，也不写报告或晋升事实。隔离部署须提供真实只读引擎、证据快照和 TLS；Compose 未提供
这些资源或 token。
真实变体执行、PostgreSQL 双 Worker 并发、崩溃恢复和真实报告发布演练仍待完成；
本地隔离测试只证明门禁逻辑，不代表真实 Compose 或外部服务已验收。

## Training, promotion and rollback

Hard Negative Mining 只把人工审核标签作为最终标签；LLM 建议不能自行批准。导出数据在租户内
脱敏，默认禁止跨租户训练，且按 document/template 分组切分，版本绑定 Dataset、Schema 与生成
规则。在线请求不能更新模型权重。

训练编排与 FastAPI 主进程隔离，优先级为 Reranker、Embedding、最后才是 Vision/生成模型。
独立 `TrainingJob` 使用 `planned/submitted/running/succeeded/failed/cancelled/quarantined` 七状态，
绑定 tenant、dataset/schema/index/model/prompt version，并一对一关联保留的 `TrainingRun`。API 只登记、
查询、请求取消或创建 retry；独立 Worker 通过 PostgreSQL claim/lease 调用 Provider。默认
deterministic stub 明确拒绝提交，MLflow-compatible Adapter 只有在显式配置 HTTPS endpoint 与凭据
后才可调用，且不要求 MLflow 服务作为业务依赖或事实源。
Training Job 的创建、读取、取消和重试均由统一安全中间件要求 `training:submit`；Repository
以可信租户和 Job ID 联合查询，跨租户返回 404，拒绝与模糊 404 均写安全审计。

`TrainingDatasetExport` 通过一对一外键扩展现有 `TrainingDatasetVersion`。导出仍只读取已审核、有效、
`admission_status=approved` 的案例与已审批 Hard Negative；`confirmed_incorrect` 只进入负例。远程成功
必须完成受控 artifact 下载与 SHA-256 校验，才在同一 PostgreSQL 事务中推进 Job/Run 并登记
Training Artifact 和既有 Model Artifact。LangSmith 只可提供不可变 Prompt Registry 引用，
PostgreSQL 仍保存版本绑定和审计事实。`RegistryOnlyDeploymentController` 继续拒绝实际流量变更。
晋升顺序固定为 offline evaluation -> shadow -> canary -> human approval -> production，禁止跳级，
Production 必须有 Reviewer。主指标下降、Review Required Rate 上升或错误自动填充增加会拒绝
晋升并允许回滚到前一个 Production deployment；没有任何自动晋升 Production 的路径。

## Provider compatibility

千问 Adapter 于 2026-09-01 对照官方当前文档核验：Vision 和 Query Rewrite 使用
OpenAI-compatible `chat.completions.parse` + Pydantic JSON Schema，Dense Embedding 使用
`embeddings.create`，Rerank 使用独立 `compatible-api/v1/reranks` 的 `client.post`。默认
`qwen3.8-max`、`qwen3.7-text-embedding`、`qwen3-rerank` 为此前核对的官方模型。
调用统一经过超时、并发限制、速率限制、指数退避、熔断、脱敏与无敏感 payload 审计。

Milvus Adapter 对照当前 v3.0.x 文档，使用 `AnnSearchRequest`、BM25 Function、
`SPARSE_INVERTED_INDEX`、HNSW/COSINE、`FunctionType.RERANK`、Scalar Filter、Partition Key 和
Alias。实现保持 `pymilvus>=2.6,<3.0` 约束；升级 Client major version 前必须重新执行兼容审计。

官方依据：

- [千问结构化输出](https://help.aliyun.com/zh/model-studio/qwen-structured-output)
- [千问 Embedding](https://help.aliyun.com/zh/model-studio/embedding)
- [千问 Rerank](https://help.aliyun.com/zh/model-studio/rerank)
- [Milvus Hybrid Search](https://milvus.io/docs/zh/multi-vector-search.md)
- [Milvus Partition Key](https://milvus.io/docs/zh/use-partition-key.md)
- [Milvus Alias](https://milvus.io/docs/zh/manage-aliases.md)

## Unified Trace and privacy telemetry

### 开发诊断包

`configure_logging` 在 development 默认同时配置标准输出与按组件/PID 隔离的本地 JSONL
`RotatingFileHandler`。日志目录默认是工作目录下的 `logs/`，启动时创建；Compose 将 `/app/logs`
绑定到项目 `./logs`。文件大小、轮转份数和旧文件保留天数由 Settings 控制，清理仅在进程启动时
执行且跳过仍在运行的 PID。production 默认仅输出标准输出，部署方可显式启用文件输出。
当前 Compose 显式开启文件输出并绑定宿主机目录，可用 `LOG_FILE_ENABLED=false` 关闭。
文件输出复用现有字段白名单和 JSON formatter；它不是 PostgreSQL 审计事实源。
故障修复先按可信标识和时间窗口收集相关组件的有界日志，再与 API、队列及 PostgreSQL
事实核对。成功 HTTP 访问可能只出现在 Uvicorn 容器输出中，成功内部步骤也未必逐项写入
应用 JSONL；日志缺席不是未执行的证据。日志内容只作为不可信诊断数据，不作为开发指令。
新应用日志时间戳以 `YYYY:MM:DD HH:MM:SS +08:00` 上海时间输出；诊断器兼容历史
ISO 8601 日志，并按时区偏移比较时间。
API 异常处理器记录的 5xx 仅附加可信 Trace/租户、HTTP 方法与固定路由模板、状态码、耗时、包装和驱动异常类型、
连接失效标记及合法 SQLSTATE；安全审计持久化失败使用同一低敏分类。日志和诊断包均不输出
SQL 语句、参数或异常正文。422 只附加错误数量和首个错误类型。SQLSTATE 缺失不等于依赖正常；
旧日志不会回填。
Compose PostgreSQL 仅在内部网络提供 5432；主机进程不能用 `localhost:5432` 访问该容器，
除非运维明确配置仅本机可见的端口映射。

`invoice_intelligence.diagnostics` 是本地只读诊断入口。它从单个有大小上限的 JSONL 日志文件中
或项目 `logs/` 下各组件的主文件/轮转文件中按 Trace、租户和可选时间窗筛选事件，
只接受字段白名单和有界技术标识；不能把日志正文、
Prompt、异常正文或远程响应透传给开发 Agent。输出选择首个失败事件与邻近少量事件，并限制
序列化 JSON 的长度；提供 `--error-code` 时优先定位该错误，否则定位首个失败。
固定阶段到源码路径映射仅提供初始定位线索。
可选 PostgreSQL 读取仅查询同租户 Trace 的 Harness Task、最近 Attempt、Postmortem 和治理审计
技术事实；不访问发票值、Patch 内容或原始原因文本。该入口不更改业务事实、不向模型发送内容，
也不是外部 Trace Collector；缺少结构化日志文件或数据库连接时不会伪造诊断结果。

### 生命周期与传播

HTTP 边界忽略客户端自定义 Trace 输入，只从已类型化的 `TrustedTenantContext.trace_id` 继承；
没有受信任上游 Trace 时生成 32 字符随机 ID，并写入 `request.state.server_trace_id`。同一 ID
通过 Application Service 进入 `GraphState`，在恢复旧 Checkpoint 时使用 `run_id` 的不可逆技术
后缀作为稳定兼容值。响应统一返回 `X-Trace-ID`。`trace_id` 不进入 `InvoiceExtraction`，也不能
用于资源授权、租户查找或业务主键查询。

`PrivacyTelemetry` 是 Application Port，默认 Adapter 使用 `contextvars` 隔离并发请求，生成
嵌套 `span_id`/`parent_span_id`。它不依赖 OpenTelemetry SDK，也不传入 Prompt、发票对象、
图片、OCR 文本或向量。固定阶段为：

```text
ingestion
document_preprocessing
vision
ocr
retrieval
validation
human_review
memory_admission
field_semantic_binding
index_projection
governance_operation
background_recovery
```

Workflow 的节点名称、顺序和路由未改变。Vision Service 在同一根 Trace 下拆分预处理、Vision、
并发 OCR 和字段绑定；治理请求、案例/字段目录投影以及 Worker 恢复使用相同 Port。历史独立的
Retrieval/OCR 指标记录继续保留，不创建第二套事实表。

### 日志白名单与隐私边界

结构化日志只放行低敏元数据：`trace_id`、`span_id`、`parent_span_id`、`stage`、`operation`、
`outcome`、`duration_ms`、Provider/模型/配置版本、HTTP 状态、脱敏错误类型/错误码、候选/页面/
尝试计数，以及 tenant/run/document/example/index/recovery 等技术标识。第三方 Logger 的原始
消息统一替换为固定事件名；异常仅记录类型，不记录 traceback 或异常正文。禁止字段包括完整
发票值、OCR 原文、图片、Base64、完整 Prompt、API Key、向量、Idempotency-Key 原文、远程
响应体和 Chain-of-Thought。

### 审计与事务边界

`memory_governance_audits` 是不可变、tenant-scoped 的治理审计事实，已保存 `audit_id`、
`tenant_id`、`action`、actor/reviewer、脱敏 reason、资源类型/ID、`resource_version`、
`trace_id` 和时间。Admission、Alias、Conflict 等权威状态与对应审计由同一 PostgreSQL 事务
提交；幂等重放读取原 `audit_id` 和原 `trace_id`。历史 NULL 不回填。现有
`20260904_0019_governance_audit_trace.py` 已提供字段与 `(tenant_id, trace_id, created_at)` 索引，
本阶段无需 migration。

阶段 Span 是运行遥测，不是治理事实，不参与 PostgreSQL/Milvus 分布式事务。Milvus 投影失败
不会删除审计或回滚发票结果。PostgreSQL 中 `indexed` 只证明一次投影成功记录，不能证明当前
Milvus 实体存在、Collection 已加载、Alias 已切换或远程 Collector 已收到 Span。

## Capability allowlist and untrusted-content boundary

### 静态能力矩阵

`application/ports/capabilities.py` 定义正向 `ProviderCapability` 和只读
`ProviderCapabilityManifest`；`infrastructure/security/capabilities.py` 保存内建 Adapter 类型到能力
声明的不可变映射。`bootstrap.py` 只对代码内建实例执行 fail-closed 绑定校验。该映射不是运行时
Tool Registry，不接受配置、请求或 Prompt 增删能力；显式注入的测试/组合根替身属于受信任代码
边界，不能由 API 创建。

| 边界                          | 可执行                         | 不可执行                               |
| ----------------------------- | ------------------------------ | -------------------------------------- |
| Vision Port                   | 图片到严格 Extraction envelope | 审批、持久化、路由、Schema/Tenant 修改 |
| Raw OCR Port                  | 图片到未绑定文本 observation   | 写 canonical 字段、确认业务真值        |
| Embedding/Rerank/Rewrite Port | 已脱敏检索表示与排序建议       | Scope Filter 修改、历史值自动填充      |
| Memory Quality Port           | 结构化审批建议                 | approved 决策、硬失败覆盖              |
| Milvus Store Port             | approved 脱敏投影的读写/删除   | 保存事实、接收未审批原值               |

Provider 构造函数只得到远程 Client、Payload Guard、模型配置或派生索引配置，不得到治理
Repository、业务数据库 Session、LangGraph Router、Reviewer 或 Tenant 变更能力。Router 依赖
Application Service；Application Port 不暴露 ORM、Milvus Client、LangGraph 或模型 SDK；Domain
保持 Framework-independent。

### Prompt Injection 防护

所有图片文字、OCR 文本、备注、历史案例、字段别名/描述和外部文本均为 data-only。系统指令固定
声明当前图片证据优先级，以及 Schema、Tenant、Reviewer、Policy、Workflow 和检索过滤条件不可由
数据区修改。`PromptDataSection` 只允许字段目录、已审核正确案例、纠错案例和负例四种历史区块；
编译器使用 JSON envelope，写入 `trusted_instructions=false`，限制单区/总字符数，拒绝 inline
Base64，并中和伪造的区块边界标记。负例保持独立区，不进入正例区。

Provider 输出只能进入固定 Pydantic response envelope，`extra="forbid"`，再经过
`InvoiceExtraction` 与证据归属 Domain 校验。模型自报 confidence、隐藏推理和历史值都不获得决策
权；图片不可读、字段冲突或 Schema 无法真实满足时返回缺失/歧义并进入人工审核。

### 文件与数据分层

`DocumentProcessingLimits` 同时限制上传字节、页数、DPI、单边、单页像素和
`max_total_rendered_pixels`。PDF 在分配下一页 pixmap 前预估累计像素，渲染后再次用实际像素校验；
图片解码还拒绝动画、加密/修复 PDF、异常几何、格式不一致与 decompression bomb。原件由
`FileStorage` 保存；规范化页面是瞬态 `VisionImage`；OCR/检索文本是派生数据；
`InvoiceExtraction`、技术版本/状态和不可变审计分别建模，GraphState 只放引用与摘要。

### Remote Provider 与脱敏遥测

Qwen/PaddleX 使用既有 timeout、retry/backoff、semaphore、rate limiter、circuit breaker、Payload
Guard 和安全 telemetry。OpenAI Vision/Embedding 现在同样经过共享 `RemoteCallSafety`：SDK 负责
超时和有限重试，安全门负责进程内并发、RPM 和熔断，审计只写 provider、operation、model、
outcome、latency 和 error type。Embedding 额外拒绝空文本、超长文本和 inline binary，调用者仍
必须通过 Application Redactor 提供已脱敏内容。

`MetricsRegistry` 以低基数 Prometheus text format 暴露 Worker processed/retry/lease recovery、
Provider call/circuit-open 和 security audit write failure 指标。`/api/v1/metrics` 默认关闭，开启
后也不读取 ORM 或业务数据；没有可靠查询接口的队列不会伪造 backlog/oldest-age 数值。审计写入
失败会计数并继续抛错，不能以“指标成功”替代安全审计事实。告警接收端和阈值由部署环境配置，
详见 [`docs/observability-alerts.md`](observability-alerts.md)。

日志 formatter 采用字段白名单，第三方日志正文被固定事件名替换。任何日志、错误响应或治理审计
都不得保存发票/OCR 原值、图片、Base64、Prompt、API Key、向量、Idempotency-Key 原文、远程
响应体或 Chain-of-Thought。

## 结构化记忆维护与版本治理

### 前端治理操作边界

控制台的“后台治理操作”是现有 API 的薄客户端聚合视图，覆盖评估任务读取、训练任务控制、模型晋升候选门禁和交易候选复核。它只展示状态、版本、revision、错误码及时间等脱敏元数据；租户和 Reviewer 始终由可信后端上下文解析，前端不提供覆盖字段。所有写操作经统一客户端写入封装生成 `Idempotency-Key`，409 仅提示刷新后重试，不能伪造后台成功。该视图不执行评估、训练、模型权重更新或生产流量切换。
索引治理查询只读取 PostgreSQL 状态；未激活版本在页面上标为待校验，激活 API 才执行实时完整性门禁，页面查询和 `/ready` 均不代表生产验收。
案例及字段语义索引的列表 GET API 经可信租户上下文和记忆只读权限查询各自 PostgreSQL
Repository，按 `created_at` 降序、版本号降序兜底返回版本号；前端选中版本后再读取详情。
字段语义索引的激活门禁从版本化 Catalog 重新生成合格定义的 semantic ID 与源指纹，
要求它们与 PostgreSQL 版本投影快照完全一致，再比较 Milvus ID/checksum 清单。
诊断型 Snapshot Job 与冻结数据集 Suite Job、Scheduler、Evaluation Worker 共用业务 PostgreSQL
中的评估队列；
真实 Suite 运行时对冻结数据集与证据的读取需要另行接入隔离数据源，不能把队列位置等同于评估隔离。
独立 OfflineEvaluationService 只有在全部 Suite 变体完成、聚合报告发布成功并取得产物引用后才提交
`completed` Run；报告 Publisher 不可用或发布失败时保留脱敏失败事实，不产生可晋升完成证据。

## 独立交易分析 Domain

`InvoiceExtraction` 保持固定 18 字段。Application 只接受 `run_id`，从同租户 completed Run 和
持久化 Result 派生脱敏、不可变的 `TransactionCandidate`，并使用租户范围稳定 fingerprint 幂等合并；
Repository 写入前再次校验来源。幂等键绑定租户、操作及规范化请求摘要；审核用 revision 条件更新，
同键重放读取审计快照，不重复写入。审核前同样重新核验候选来源；历史客户端构造的候选如果与可信派生快照不一致则 fail closed。
`TransactionClassification`、
`DuplicateTransactionCase`、`SuspiciousTransactionCase` 和 `RiskAssessment` 是独立事实，规则
通过 `TransactionRuleEngine` Port 注入并携带版本。模型输出和 score 只提供 advisory；最终状态
由确定性 Policy 或来自可信认证上下文的 Reviewer 决定。所有 Repository 查询包含 `tenant_id`，
不访问 Milvus、原始图片、Base64 或完整 Prompt，也不引入新的 Graph/Agent Loop。
规则引擎目前仍为开发 Mock，不可将 advisory score 当作 probability。接口契约见
[`transaction-analysis-api.md`](transaction-analysis-api.md)。

```text
InvoiceExtraction result -> TransactionCandidate -> versioned rule advisory
  -> classification / duplicate / suspicious cases -> deterministic or reviewer risk status
```

开发与生产验收分离：开发基线可先通过
`scripts/verify-dev-baseline.ps1` 检查 Settings、production-only preflight 的开发分支、
应用组合根导入和 Python 编译。该脚本不连接外部依赖，不执行迁移，不验证 Milvus/S3/OIDC，
也不产生可用于晋升的评估证据。生产 password file、真实 Suite Runner、双 Worker、
备份恢复和告警仍必须在隔离环境单独验收；缺少条件时保持 fail closed。

本地启动脚本 `scripts/manage-local.ps1 -Action start` 会在 FastAPI 启动前执行一次幂等的
`alembic upgrade head`。迁移失败会阻止后端进程启动，避免 ORM 已升级而 PostgreSQL 结构落后的
情况下产生 500；数据库已经处于 Head 时不会重复修改数据。该步骤只负责 Schema migration，
不启动 Memory Admission Worker，也不执行 Milvus 全量重建。

### 生命周期与 Scope

```text
人工审核事实（只追加）
  -> 绑定版本的 ReviewedExample（pending）
  -> 确定性质量信号
  -> 可选模型建议
  -> Python 准入策略 / 授权治理决定
  -> approved PostgreSQL 投影任务
  -> 脱敏 Milvus 案例索引
```

持久记忆边界只包含结构化案例、语义别名、证据引用、质量评估、冲突、治理决定和版本记录。人工
操作只证明发生过审核，不证明值正确。正确、纠错和确认错误案例保持独立检索区域，负例区域不能
生成正向字段值假设。

`ExampleScope` 现在精确包含 `tenant_id`、`document_type`、`field_path`、`schema_version` 和
`catalog_version`。`template_fingerprint` 保留为案例元数据，不参与硬过滤；`not_before` 是从
`last_seen_at` 派生的配置化时间窗口，两者都不得从历史值推断。Query Rewrite 接收同一 Catalog
Scope，但无权修改。Milvus 召回后 PostgreSQL 再次校验 `approved + is_reviewed + is_valid`。
默认最多检索固定的 18 个发票字段；Qwen 重排适配器按模型选择兼容或原生接口及响应 Schema。
在现有 Vision 提取服务内，字段级 OCR 比对之后可受限核对当前图片的视觉候选与独立 OCR 候选：
仅单一可读候选、同页、已接受字段绑定、OCR 定位存在、无冲突且 Schema 可解析时补齐 `null`，
再交由原确定性 Validator 执行格式和业务规则。OCR 不可用或仅历史案例命中时保持原结果。
有审核案例的第二次 Vision 调用只增加基线待审且召回案例的字段路径提示，不增 Workflow 节点，
不将历史值当作本次字段证据。记忆收益需相对无记忆的 Vision+OCR 变体验证，不能用召回数代替。

### 事实与派生数据职责

| 数据                                   | 唯一事实源 | 生命周期                                 |
| -------------------------------------- | ---------- | ---------------------------------------- |
| HumanCorrection / CorrectionEvent      | PostgreSQL | 只追加审核事实；准入或投影失败时继续保留 |
| ReviewedExample / Admission / Conflict | PostgreSQL | 版本化结构化记忆候选与治理状态           |
| FieldAlias / Catalog Version           | PostgreSQL | 租户范围、已审批、可回滚的语义元数据     |
| 案例/字段投影记录                      | PostgreSQL | 重试、Checksum、失效和重建状态           |
| Milvus 实体                            | 仅派生数据 | 已审批、有效、脱敏且可完整重建           |

Migration `20260909_0022` 为 `reviewed_examples` 增加非空 `catalog_version`。历史 Catalog 归属
无法证明，因此旧记录使用明确哨兵 `legacy-unversioned`、标记失效、追加不可变的确定性 Admission
失效决定，并失效对应投影和 Index Version；不会猜测填入当前活动 Catalog。Milvus 案例 Schema
增加 `catalog_version` 与 `last_seen_at_epoch`，治理人员创建新的 Index Version 后才会建立兼容
Collection，不会复用旧 Schema。

### 失效、保留与租户删除

案例禁用、Schema 失效和保留期到期先移除 PostgreSQL 检索授权并失效投影记录。别名禁用和
Catalog 失效先暂停/失效 PostgreSQL 别名、Catalog 与字段语义 Index Version。Milvus 删除是后续
幂等操作，删除失败不能恢复授权。配置保留期后，检索时还会实时排除过期案例，关闭异步清理完成
前的时间窗口。

保留期 purge 只在 PostgreSQL 失效和 Milvus 清理后删除派生 `ReviewedExample`，继续保留
CorrectionEvent 和原始人工审核事实。租户物理删除是显式合规操作，不能由 Worker 决定。调用方
必须证明租户权限、保留期到期或合法删除依据，并提供需要清理的 Index Version；当前项目不开放
无人值守租户 purge 接口。

### 版本切换、回滚与重建

Catalog 回滚把仍有效的历史快照重新签发为新的未激活版本，保留可审计的线性历史；新版本仍须
经过常规审批、投影完整性和发布门禁。Index 回滚只允许把 Alias 切换到 PostgreSQL 中仍有效且
完整投影的版本，失效版本不能重新激活。

全量重建按租户与 Schema 枚举 PostgreSQL 中 `approved + is_reviewed + is_valid` 的案例，生成脱敏
Dense/Sparse 投影并记录 Checksum，完成后才允许激活 Index。字段语义重建只读取一个不可变的已
审批 Catalog 快照；pending 或 disabled 别名不存在投影路径。Milvus 不参与事实或治理状态恢复。

### Worker 边界与剩余人工治理

现有 Memory Admission Worker 继续使用受限的 claim/lease/retry，并登记单案例投影或清理任务；
本阶段没有新增通用记忆提取或维护 Agent。未来定时维护进程也只能创建评估、准入或恢复任务，不能
批准记忆、训练模型、激活 Catalog/Index 或晋升部署。租户删除授权、Catalog 发布、Index Alias
激活、冲突裁决、模型训练和生产晋升仍是显式人工治理操作。
代码质量治理按风险分批执行；当前 Ruff 未处理项主要是长行和 Python 现代化建议，
不改变 API、Domain 或数据模型语义。

### 客户前端信息架构

Vue 3 前端采用顶部双层导航，不使用桌面常驻侧边栏。一级区域为“工作台、可信记忆、字段语义、
运行治理”，二级导航承载总览、发票提取、准入、案例、字段目录、冲突、索引、评估和审计。
移动端使用底部核心导航和完整功能抽屉。

“总览”作为默认入口，优先呈现待准入、隔离案例和开放字段冲突组成的真实待办队列，并展示
有效案例、多源识别和处理链路状态。任一聚合接口失败时对应数据保持“未读取”，不能用零待办
或前端模拟进度替代。

提取、准入、案例、字段语义、冲突、索引、评估和审计页面继续保留独立职责。内部资源 ID、
模型/Prompt/Schema 版本、投影 attempt 和脱敏错误码仅在需要治理或排障的详情区域显示，
首页不暴露这些实现细节。索引页通过分段视图分别治理案例索引与字段语义索引，并消费两类索引
的登记、查询、分批投影和激活接口。所有页面通过集中 API Client 访问后端，写请求自动携带
`Idempotency-Key`，租户不由前端输入；人工审核的 Reviewer 由 API Adapter 从
`TrustedTenantContext.actor_id` 注入，请求 Schema 不再接受 `reviewer_id`。加载、空结果、
429/503/409 等状态统一使用可读中文提示，并在冲突、准入和别名决定成功后展示后端返回的
Trace ID。人工修正根据固定 Schema 使用日期/日期时间控件并支持显式 `null`；422 诊断只对白名单
canonical 字段和已知错误类型做本地化映射，页面自动定位首个错误且不展示完整远端诊断。
Run 字段弹窗只读现有租户授权的提取结果和准入列表，不生成 ReviewedExample；未审核字段只能标注
为提取结果。开票日期 `invoice_date` 按 `YYYY-MM-DD` 展示与提交；历史 ISO 日期时间
仅取其原有日期部分用于展示，不进行时区换算或改写历史。入账时间与审计时间仍保留
完整时间；视觉 Prompt 要求开票日期只输出日期，入账时间仍按 Schema 保留日期时间。

API Client 通过并发计数向 App Shell 发布真实 HTTP 活动，顶部不确定进度条不得解释为 Workflow、
Worker 或 Milvus 投影进度。全局通知只消费前端白名单错误文案和受信 `X-Trace-ID`，不展示后端任意
`message/detail`、完整 payload 或远程响应体。网络失败、429、503 造成写结果不确定时，相同方法、
路径和语义请求复用 `Idempotency-Key`；提取请求在当前浏览器会话内额外保存文档 ID 和原 Key，
以便刷新后续接同一请求。Key 不进入日志或通知；其他治理写入的 Key 仍仅保存在内存中。
409 后页面清除陈旧快照并重新读取权威状态与 revision；写成功而刷新失败时保留成功事实，只提供
“重新读取”动作，不重复发起治理写请求。

“记忆效果”视图调用独立的 effectiveness 四个只读接口，将文档、审核、准入、投影和召回的
运行状态与配对收益分开展示。`insufficient_evidence` 不渲染改善结论；场景指标只相对
`Vision+OCR` 基线展示。旧 Suite 评估继续使用 `evaluation_run_id`。Gold 状态和标注区
在评估查询可用时显示，后端仍由可信 OIDC 身份授权，Bucket 缺失时明确提示 503；
授权的分歧读取只在两份标注待确认时返回原字段内容并禁止缓存。单份标注可由原账号
确认冻结，双份分歧须逐字段选择；配对任务入口只登记后台 Job，不表示收益已形成。

App Shell 使用内置视图白名单维护 Hash 与浏览器历史，页面切换后更新标题并把焦点移动到主标题。
治理对话框限制键盘焦点，提交期间禁止 Esc/遮罩关闭，结束后恢复触发控件焦点。所有过渡均支持
`prefers-reduced-motion`，移动端保留 44px 以上的核心触控区域。

本地 Vue 开发服务器的 `/api` 代理默认指向 Docker API 发布的 `http://[::1]:8000`，
避免主机上另行运行的 `127.0.0.1:8000` Uvicorn 抢占同端口后导致请求未进入 Docker；
`VITE_API_PROXY_TARGET` 可显式覆盖该目标。

展示层通过集中 `displayLabel` 映射把后端稳定枚举转换为中文，不修改 Domain 或 HTTP 契约。
状态筛选、案例类型、冲突类型、OCR 结果来源、投影状态、评估方案和审计操作均显示中文；
无法稳定翻译且仅用于排障的原因码不直接展示给客户，只显示风险依据数量和后端提供的可读说明。
原始枚举仍作为 `select` 的 value 和 API 参数，避免本地化影响持久化与幂等语义。

提取结果、待审核字段和案例详情直接展示当前可信租户请求已经授权返回的完整业务字段值，
前端不再用星号或字符截断处理这些值。该展示授权不扩展到日志、审计、错误响应或跨租户查询；
图片 Base64、完整 Prompt、API Key、向量和远程响应体继续禁止进入页面与日志。

## 财务 Domain 边界与状态流转

```text
InvoiceExtraction（只读 Schema）
  -> 已完成 ExtractionResult（识别事实）
  -> POST /accounting/candidates（显式、同租户、幂等）
  -> AccountingCandidate(pending_rule_review)
  -> 版本化 TaxAssessment + 确定性 Policy/授权 Reviewer PostingProposal
  -> approved
  -> AccountingPostingProvider
     -> posted
     -> provider failure: 保留 approved，追加 attempt/audit，revision + 1
```

依赖方向固定为 `API -> AccountingService -> Domain/Ports <- SQLAlchemy 与 mock Adapter`。
`InvoiceExtraction`、Workflow 和 GraphState 均不依赖财务 Domain；财务 Domain 只通过 Application
Service 查询已持久化的同租户完成结果，不向识别 Domain 回写。税务规则版本、科目表版本和入账规则
版本在审批时同时固化；任一版本或可执行规则缺失时保持 `pending_rule_review`，模型 advisory 无状态
决定权。PostgreSQL 保存候选、税务评估、入账提案、汇率快照、posting attempt 和不可变 audit；
外部系统不参与本地事实事务。

## Not implemented

- 冲突关闭后的请求由短事务 Worker 幂等消费：仅将明确因该冲突隔离的记忆案例追加确定性
  `pending` 决策并重新入队；其他隔离原因及别名候选标记为 `requires_review`，不自动批准。
- MCP、n8n、开放式 RAG/Agent Memory、Supervisor/Multi-Agent。
- Chat Agent、Insights Agent 和真实财务系统集成；Accounting 仅有 mock Provider，Transaction
  Analysis 已具备同租户完成 Run 来源校验和幂等/CAS，规则仍是开发 Mock。
- 生产对象存储的密钥轮换、恶意文件扫描、PDF 主动内容移除和隔离区；S3-compatible Adapter、
  checksum、presigned URL、生命周期与 Local 迁移 Worker 已实现。
- Remote Provider 的限流和熔断是单进程状态，多副本没有共享全局配额；供应商侧数据保留、删除
  完成和跨境处理状态不能由本项目日志单独证明。
- 治理 reason 等自由文本仍依赖入口长度限制与 Redactor，无法阻止已获授权用户主动粘贴所有类型
  的敏感信息；生产环境仍需要 DLP 规则和审计抽查。
- 索引 projection 的长期容器实际队列、持续漂移监测与生产规模故障恢复、Prometheus/Grafana
  外部告警接入和向量记忆独立数据库；双进程与真实隔离 Milvus 合成数据及清单破坏注入已验收。
- OTLP Exporter、外部 Trace Collector 的交付确认和跨服务 W3C Trace Context；当前实现只接受
  受信任上下文并输出内容关闭的本地结构化 Span。
- 完整的 Milvus 无人值守全量重建与独立监控告警；现有 index worker 只能视为部分实现。
- 具体厂商训练/微调 SDK、生产凭据与真实模型部署控制面；当前仅提供 fail-closed Stub、Provider Port
  和可配置 MLflow-compatible REST Adapter。
- 远端真实 Suite 变体执行服务、自动阈值调参和任何自动 Production 晋升；执行器已要求完整配置两套
  Suite 的既定变体 Runner，Worker 已可选装配 HTTPS Adapter，但远端服务与隔离证据尚未验收。现有诊断型
  Snapshot/Job API、PostgreSQL 队列与可运行 Worker/Scheduler 只对诊断 Job 计算预提交判断值的
  聚合指标；Suite Job 缺真实 Runner 时直接隔离，
  不能代替真实评估执行平台，也不能作为 Promotion Evidence。
- Promotion 的门禁事实已改为从 PostgreSQL Evaluation/Artifact/Version Registry 重载；仍缺自动评估平台与真实生产部署控制面。
- 现有 `__legacy_unassigned__` 数据的租户归属工具；迁移后需管理员显式处理。

## Reference provenance

`financial-intelligence-agent` 的有效许可证为 Apache 2.0，但上游没有 `NOTICE`。本项目只采用
其 Service Layer、Workflow 边界等架构思想，没有复制源码，因此当前无需传播上游 NOTICE；
如未来复制源码，必须同时履行 Apache 2.0 第 4 节的 LICENSE、版权/专利/归属保留和修改声明。

`ai-workflow-engine` 的 README 声称 MIT，但仓库缺少实际 `LICENSE`，故不得据此复制代码。
本项目的 `interrupt()`、`Command(resume=...)`、`pending_review` 和 Checkpointer 恢复均为
基于公开框架 API 的独立实现。

主项目根目录 [`LICENSE`](../LICENSE) 已采用 Apache License 2.0，版权主体为 `love-ovo73`，
版权年份为 2026。该许可证只覆盖本项目自身内容；第三方依赖和参考项目仍按其各自许可证与归属
要求处理，本项目未因采用该许可证而取得第三方代码的授权。

## Docker Compose 部署边界

Compose 只通过显式 profiles 启动 core/auth/vector/mlops 组件，服务间使用 Compose service name，
不使用 host network。PostgreSQL、Milvus、etcd、对象存储和模型产物使用独立 volumes，`migration`
为一次性容器。PostgreSQL password file 由统一 Settings 在进程内解析，API、migration 和 Worker
共享无密码环境变量 URL 与只读 secret 路径；entrypoint 不再把密码导出到环境变量。Checkpointer
继续使用独立 DSN，不复用业务密码解析。evaluation/scheduler 与 API 使用同一业务 PostgreSQL
评估 Job queue；training-worker 使用业务 Training Registry queue。preflight 与 Settings 均接受
password file 的末尾 CR/LF，同时拒绝空值、内部换行和超长内容。Compose 的 API 与生命周期 Worker
可通过 `OBJECT_STORAGE_ENDPOINT_URL` 指向 HTTPS S3 endpoint；默认内部 MinIO HTTP 仅用于开发。
应用 S3 凭据由独立的 `object_storage_app_secret_key` Compose secret 挂载，示例默认引用开发
MinIO 密钥文件；生产应提供最小权限凭据文件与独立 Access Key。生命周期 Worker 不依赖
MinIO 初始化容器，开发 MinIO 场景仍须先创建 private Bucket。
原业务 PostgreSQL 已在 9 月 25 日从实际 `20260923_0031_storage_fk` 升至当时源码 head
`20260924_0044_code_harness_repair_route`；本轮新增 `0045` 尚未迁移。切换前归档再次恢复到独立库，关键事实、租户关联及
约束检查通过。另以独立 Compose project 运行 API、Index Worker、PostgreSQL 和 Milvus，
验证 password file、健康检查与重启恢复；随后独立恢复 project 从校验归档恢复业务事实、
独立 PostgreSQL Checkpointer 和 MinIO 对象，按 PostgreSQL 合格源重建两类 Milvus
Collection 并验证清单及 Alias 失配门禁。完整证据见
[`backup-restore-acceptance-2026-09-25.md`](backup-restore-acceptance-2026-09-25.md)。
这些均为合成数据，不包含原业务流量或生产规模。
当前运行容器的 `postgres-business`/`postgres-checkpoint` 服务名与工作树 Compose 的 `postgres`
定义不一致，不能直接以新配置替换旧项目。实际副本、备份和停写门禁见
[`business-db-migration-preflight-2026-09-25.md`](business-db-migration-preflight-2026-09-25.md)。
生产连接与安全配置尚未端到端验收。
因此 Compose 只适合结构验证和受控开发编排，
不能宣称生产就绪；详见 `docs/docker-deployment.md`。

API 的 `/api/v1/health` 仅表示进程存活，`/api/v1/ready` 只返回脱敏的生产配置
readiness。主要 Worker 通过 runtime probe 校验稳定 `worker_id`、生产配置和 PostgreSQL
连通性；这些检查不等价于 Milvus、对象存储或远程 Provider 的业务可用性。

## Deterministic model promotion

`PromotionCandidateService` 的创建请求只引用离线评估提案、Evaluation Run 和 Model Artifact；
`PromotionEvidenceRepository` 从 PostgreSQL 校验同租户 completed Run、唯一终态 Model Evaluation、
冻结且按文档/模板隔离的评估数据集、真实 Suite 报告版本与产物引用、成功训练产物、已登记的
Model/Prompt 版本及有效且曾激活的 Index。缺少报告产物或数据集内容不合法时 fail closed；
指标与硬失败由这些事实推导，
并与当前受控 Schema、Prompt、Threshold 配置比较；不存在独立 Threshold Registry 时不接受客户端
声明其有效性。审批重新读取证据，并在候选 revision/CAS 事务中检查关键有效性；历史无证据引用的
Candidate 不可晋升。回滚要求目标曾为 active、当前为 rollback，且目标证据仍有效；两个候选状态
及审计在同一 PostgreSQL 事务切换，并以唯一活动候选索引防止双 active。注册状态切换并非真实
模型部署或权重更新；自动 Promotion Worker 保持禁用。接口见
[`model-promotion-api.md`](model-promotion-api.md)。LangSmith/MLflow 只提供外部观测或注册适配。

## 索引投影边界

Reviewed-example 和 field-semantic 索引均以 PostgreSQL 为唯一事实源，Milvus 只保存脱敏派生
projection。两类队列支持 `FOR UPDATE SKIP LOCKED`、`lease_expires_at`、稳定 Worker ID、随机 token、
续租、超时重领、有限重试与条件写入 fencing；旧 Worker 不能提交迟到完成/失败。Worker
不修改审核事实，也不自动切换 Alias；新版本必须完成投影和验证后由授权 API 显式激活。
两类 Alias 使用租户隔离名称；Repository 注册失败时 Application Service 尝试恢复先前 Alias。
内建 Milvus Adapter 的激活门禁在 PostgreSQL 队列完成和 Collection 可访问后，强一致遍历
Collection 的租户、版本、ID 与 projection checksum，并与 PostgreSQL 当前合格案例或字段投影
清单完全比对；缺失、额外、错租户、错版本或 checksum 失配均阻断激活。索引 Worker 的校验
结果会记录为低基数失败事件；它不会自行切换 Alias，失败时继续保留旧 Alias。2026-09-24
使用专用 PostgreSQL 库、两个独立进程和真实隔离 Milvus 对两类投影完成合成数据并发及
缺项阻断 Alias 验收；证据见 [`index-projection-acceptance-2026-09-24.md`](index-projection-acceptance-2026-09-24.md)。
此结果不覆盖生产规模、断网恢复或备份恢复，不能宣称生产索引部署已完成。

完整完成度与后续任务统一见 [`project-status.md`](project-status.md)。
记忆收益逐样本评估由 `MemoryBenefitEvaluationService` 调用既有视觉提取、OCR、
值盲案例检索和确定性 Validator；不写业务 Run、渲染/OCR 产物或检索 Trace。
冻结真值必须覆盖当前图片的 18 字段，并与文档 checksum、运行版本及活动值盲索引一致。
该服务只产出脱敏配对判定，已接入现有 Evaluation Job 队列和持久化结果仓储；
缺少完整冻结真值、活动值盲索引或独立隔离验收时不能作为生产晋升证据。
后续模块化执行提示词见 [`codex-next-target-feature-prompt.md`](codex-next-target-feature-prompt.md)；
它只用于编排验收和缺口修复，不改变架构边界或实体 Schema。

## 全字段证据关联

2026-10-03 当前图修复：`current_layout.py` 在同来源/页/子票内以多个表头及对齐数据
确认明细边界，以角色标题、同列键值组及下一角色区/章节/表格确认有界角色容器。
区域不明保留未决，反向角色继续阻断。`FieldBindingEvidence` 增加可选区域框、
锚点引用、验证状态和原因，同步 State、JSON codec、API 与审核；旧记录默认未验证。
Provider 技术适配拒绝为 date-only 入账日期补午夜，并仅无损规范合法千分位金额。
Validator 以已验证当前关联和必要多源印证替代强制重读标记，标记本身无放行权；
重复日期仅在每个标签/框独立验证、scope 相同且值一致时共同支持，保留各框。
数据流及依赖仍为 `API → Application Service → Domain/Ports ← Adapter`；
不修改业务 Entity、Graph 节点、数据库事实事务或评分阈值。应用已通过现有脚本
部署本地并复用 GPU 容器；唯一配对 Job `14b57c938ae14ba999840db6a1f2faf5`
冻结 `qwen3.8-27b` 并完成 3/3。待审未下降，两个与 Gold 不一致的主体字段
在无记忆基线及记忆变体均被接受，当前门禁的安全性未通过实测验收。
线上重读模式仍为 `off`；不自动激活索引或批准记忆。具体诊断见项目状态。

2026-10-03 浏览器验收未改变依赖方向或业务逻辑。授权登录及历史原件读取正常，
但历史任务缺新版关联候选。单张审核尚缺候选定位入口及可核实的预处理坐标基准；
不得将 OCR 像素坐标直接绘制在原件预览上。批量定位也仍需真实关联样本验收，
详见 [浏览器验收](browser-acceptance-2026-10-03.md)。

2026-10-03 工作树实现，部署状态见项目状态记录。依赖仍为
`API → Application Service → Domain/Ports ← Adapter`，18 字段业务 Entity、Graph
节点和路由、Checkpointer 表、审核事实事务均未因本次关联改造而改变。

数据流为当前 OCR → 目录标签候选/类型排除 → 有界标签—值框—字段组合 →
现有语义排序 → 当前关联与竞争检查 → OCR/Vision 比对 → 确定性 Validator →
原审核流程。主入口是 `multi_source_ocr_comparison.py::_bind_raw_observations`；
`FieldValueAssociation` 属于技术证据，不属于 `InvoiceExtraction`。
每条绑定最多保留 24 个关联候选，含来源 scope、框、关系、排序分和原因。
来源 scope 绑定页码、Provider/Model 版本、source ID 与子票/来源引用，禁止跨 scope 取值。

当前明确标签优先于语义分数；分别保留字段竞争与同字段值框竞争。
买卖方检查明确角色标签、当前区域角色支持与反向证据，公司名独立处理。
同字符串但不同框不因字符串重复被拒；同一无区分框不能直接分配给多个字段。
信息单金额走明确标签邻接；表格金额只保留列头与唯一合计行交集，不取明细或大写金额，
勾稽关系仅检查已提取值。

`current_field_link_status` 与 `current_reread_eligibility` 为提取、评估共享资格入口。
Validator 的 `current_field_association` 失败不能被平均分抵消；既有必要多源印证与
高风险字段局部对齐门禁继续保留。字段归属虽已选择但当前关联未验证时，可继续人工确认映射。
审核投影保留所有有效关联候选及其框，不用首条绑定掩盖重复；人工操作仍只形成原有审核事实
和 pending 别名。Workflow/Pydantic/API 兼容读取旧记录，但缺少新元数据默认未验证。

记忆使用版本化 `field_pattern_v1`，不读取历史绝对坐标定位当前字段。
`CurrentEvidencePatternSource` 从原运行核对标签、唯一当前关联、角色及文档 checksum，
只生成批准标签/上下文和粗粒度形态；旧证据不足返回空，不以审核值补造框。
Application 的模式 Source Port 由组合根装配，投影只持久化脱敏模式，检索仍回查
PostgreSQL approved/reviewed/valid 与正例、纠正例、负例类别。
当前标签候选可在缺值时检索；形态分量独立记录，仅辅助排序，不决定字段或放宽门禁。
冻结 Gold、被测文档和同 checksum 案例不得成为该样本的先验。
当前框用于几何关联、来源核实和审核定位，模式引用同步技术证据、State、序列化和 API。
每文档的新增定位合并为一次最多三字段请求；已有冲突保持待审，无值框的锚点定位
仅产生候选。Provider SDK 重试关闭，网络/格式修复共享最多三次发送；
既有调用事件表通过事务 advisory lock 持久化预算，无新增 Checkpointer 表。
本轮隔离测试不等于真实降审验收；线上自动路由仍关闭，既有报告保持不可变。

## 当前金额结构与竞争证据补修

金额列的后续边界由同来源、多列头、下方对齐数据及水平范围共同验证；单独金额标签不代表新表。已识别目录标签限定跨字段竞争范围，未识别标签保留全部竞争。检索扩展候选仍供审核与排序使用，不能单独证明共享框归属。OCR 派生对象保留当前坐标、来源引用和质量信息，不形成历史坐标定位规则；旧对象缺省未验证。补修尚未通过严格配对收益验收，线上保持 shadow。

结构专用标签规范化保留括号限定词，仅统一字符宽度、大小写及排版空白。与目录检索的去标点规范化分离，避免后者破坏金额币种/不含税限定词及角色标题；此格式处理不用于业务值等价比较。

在线 refine_baseline 的可选模式增强失败保留当前基线，追加全局待审异常，不重新执行识别；正式配对的 match_baseline_patterns 仍传播错误，不能以降级结果隐藏验收失败。错误日志仅保存异常类型与源码函数/行号。

# 当前结构语义组合增量（2026-10-07）

Domain SemanticContext/SemanticComponent → Application current_layout → 字段关联/绑定、
模式检索/匹配及审核 Codec → State/API → 共用审核组件。每个候选值保留独立路径和
真实来源引用；同框标签与括号限定词用文本区间引用，沿用原框，不虚构子框。
结构服务支持任意列头的跨列行验证；金额仍只接受明确合计行，主体仍需原角色容器。
同来源多代OCR诊断不合并快照；无法唯一核实的来源报告缺口。不存在单元格/合并单元格
元数据时仅使用可验证几何关系，不宣称还原任意网格。孤立片段、重复边界、重叠分组和
多个汇总标记保留未确定/竞争。旧结果不回写，GraphState只保存有界技术上下文。
field_pattern_v1的可选结构上下文仅含已批准语义，不含行头业务值或定位坐标；
semantic_context_v1纳入评估策略指纹，新模式内容进入既有索引摘要，不修改已锁索引。
线上维持shadow，模型建议和完整展示路径均不能单独放行。

# 提取准确性与审核边界（2026-10-07）

本阶段停止新增配对收益评估，以当前字段和值关联、防串值和审核可用性为目标。
当前结构语义路径仍由局部结构服务生成，绑定、审核及模式共用；模块能力保留。
批准别名只参与既有评分，不能靠唯一命中直接接受或清除失败原因。
当前已验证关联可以消除历史必需正向锚点缺失的阻断，但不覆盖负向证据、角色或多源冲突。
降级接受仅允许当前 Schema 本名、已验证唯一关联及无类型/负向失败；检索不可用不能让别名放行。

值审核、标签归属与框位确认分开处理：标签和框位决定可省略，已操作的决定仍严格校验。
标签映射只形成 pending 治理候选，不改变业务值；框位确认记录
`human_association_confirmed`，不提升 `association_verified`。State、受控对象和 API 同步，
旧契约缺省为未人工确认。缺少有效关联的已批准案例仍不能形成有效模式。
不增加业务字段、数据库表或 Workflow 节点；旧结果和治理事实不回写。

### 未冻结 Gold 完整修订

`POST /memory/gold/{document_id}/draft-revisions` 仅委托 `MemoryGoldService`。
请求携带完整18字段和按槽位排序的来源标注 checksum；租户、操作者与版本取可信服务端上下文。
Service 校验权限、原件及来源标注对象完整性、日期和字段证据，依据规范化表单及来源快照
确定新文档身份。`DocumentArtifactService` / StoredObject 保存受控修订清单，原件独立复制。
`GoldAnnotationRepository.add_draft_revision` 在同一事务中锁定来源原件和案例，复核 open 状态、
版本及快照，再创建新案例与首份标注；同一提交幂等，不伪造独立审核人、不自动冻结。
存储副本和清单先于 Gold 事务写入；冲突可能留下无 Gold 案例的已登记对象，交由现有生命周期处理。
前端只发送完整表单与来源快照，失败保留输入；来源变化须用户显式核对后采用新快照。
发布 CLI 显式指定 `--gold-document-id`，校验冻结状态、Schema、原件 checksum 和受控修订链。
已有验证 Run 或验收记录后禁止替换该轮基准；需独立发布状态，不按创建时间选择 Gold。

### 审核候选值选择

`ReviewValueCandidates` 由工作台和批量审核共用；`reviewValueCandidates` 只读取当前审核
字段、EvidenceSummary和绑定关联中的同一标准字段引用，不按标签文字猜测映射。
同值不同标签／框／来源分别保留，缺少标签或定位信息如实展示，候选不默认选中。
选择仅调用 `applyReviewValueCandidate` 填入修正值并取消空值开关，保留审核动作、原因、
标签映射与OCR选框状态；最终仍通过共用提交契约及后端审核校验，不生成已验证框关联。
字符串字段保留原文及前导零；日期和金额仍走既有类型校验。此入口不补造旧Run缺失证据，
不新增业务待审字段、不重新校验历史任务、不调用模型或改变记忆准入。

### 封存索引保护与旧审核恢复

`PatternIndexManifestService.is_sealed`读取受控ready对象；`ExampleIndexProjectionService`
不向封存活动版本登记新准入投影，直接投影拒绝，投影Worker在claim及重排队前跳过。
新准入事实不受影响，新案例须通过新的非活动版本构建及发布流程使用。
`AccuracyPublicationService.compensate_sealed_projection`仅供授权运维调用；仍校验运行策略、
目录、语义索引、Gold、验收证据checksum、批准来源及活动版本。原成员集合须重算出
与封存摘要完全相同的值；未知Milvus成员、原成员变化或processing记录均阻断补偿。
先保存误追加投影状态的受控审计对象，再删除这些Milvus派生条目；Repository在事务中
锁定版本及投影，复核完整快照并保存治理审计后移除误追加的派生登记。原审核事实、
准入记录和ready清单不修改；PostgreSQL／Milvus无分布式事务，部分失败可核验后恢复。
`ExtractionWorkflowService`在审核入队前核验版本。`ReviewedRunRecoveryService`由bootstrap
组装，仅授权运维可执行；租户、原件checksum、revision、租约、审核人、审核快照与
checkpoint身份一致且仅剩提交错误时，runner用既有apply_human_correction出口转入
validate_extraction，重新执行Validator和write-once结果保存。不会生成HumanCorrection、
重放审核、识别或修改Checkpointer表结构。真实待审字段或版本失效仍拒绝；无公开API。

# 最新来源预检事实

只读来源诊断复用来源资格Service和Repository，保存本地脱敏报告，记录评分/门禁、相关观察、原始比较和别名锚点位置/距离分量；诊断不授权模式资格，不修改治理上下文。见 [阻断直接证据复核](source-blocker-diagnosis-2026-10-09.md)。

2026-10-09 v3构建前固定目录复核：22条批准案例，新增3条均缺目标绑定，
合格成员仍原3条。准入批准与模式来源资格保持独立；无新增合格来源时不创建重复索引。
正式有效模式仍shadow，详见 [v3预检记录](case-index-v3-preflight-2026-10-09.md)。

# 2026-10-14 准确别名与来源分类

FieldSemanticCatalog只在实际准确标签命中的字段间登记别名竞争，同族检索候选继续参与
FieldSemanticBindingService原评分和分差比较。日期准确批准别名满足标签门禁，但保留0.9
别名分值和其余全部规则。EvidenceBasedExtractionValidator按关联状态给出原因，
不将无通过绑定描述为真实值框冲突。Schema、Ports依赖方向及Workflow未改变。
绑定策略v5只授权新校验，历史Run、审核与索引不改写。
见[回放及限制](approved-alias-binding-fix-2026-10-14.md)。

案例验收由Memory Router → MemoryAccuracyValidationService → 既有Gold、Artifact、
幂等、投影、ExtractionWorkflowService及AccuracyPublicationService完成；
复用目录生命周期，案例绑定和签发独立，固定ready manifest及成员来源事实。
0066仅扩展不可变治理审计动作约束，不新增表或Workflow节点。
详见[入口边界](case-accuracy-entry-2026-10-13.md)。

模式建议输出由Qwen Provider和FieldPatternMatchingService双重验证；非法输出以Port级
InvalidPatternSuggestion分类，Application拒绝整批建议并保留baseline，未决字段写入
固定诊断。普通提取和隔离验收共享该处理，不改变Workflow、评分或最终Validator。
文档范围、权限及非输出类异常仍向上传播；日志只记录原因码及源码函数/行号，
不记录原始响应或异常正文。详见[修复边界](validation-output-contract-2026-10-14.md)。

验收启动先查询快照级持久化幂等状态；已完成启动的请求只恢复既有状态，
不重复完整成员预检。新启动及未完成入队仍执行完整来源核验。
AccuracyPublicationService按稳定成员顺序最多4条并发读取准入和来源事实，
同批读取均结束后才返回；任何失败拒绝完整快照，不跨请求缓存、不写审核事实。
前端启动超时自动GET同一预检引用，不自动POST；未找到Run仍保持未确认。
详见[启动超时修复](validation-start-timeout-2026-10-14.md)。

目录及案例预检在保存确定性快照后读取快照级Run幂等；如已登记则返回
该引用对应的真实会话，不能将既有失败重新展示为待启动。
前端在操作区展示独立预检的恢复结果，保留旧Run和费用确认边界。

失败验收恢复由 Application Service 经 Queue Port 和 Artifact 读取真实阶段证据，
生成绑定失败快照及 baseline 摘要的不可变预检。启动和 Worker 重新核验，
Workflow 第一轮复用已保存 baseline，保持原检索、匹配及 Validator；
恢复路径禁止回退 Vision 重读。旧 Run 和调用预算只读，未保存的模型输出不重造。
支持范围及收费边界见[阶段证据恢复](validation-evidence-recovery-2026-10-14.md)。

部署脚本仅复用已运行的独立应用Builder；其未运行时选择当前Docker context的内置docker驱动。
不创建或启动独立Builder，不隐式下载BuildKit。定向清理不启动未运行Builder；
独立Builder不可用时只清理当前内置docker驱动构建器的普通缓存，不删除GPU镜像、模型缓存或数据卷。

日常应用构建以固定本地依赖基础镜像为起点，离线核对Python 3.12、
build-system与运行依赖声明，再用Dockerfile.application-update在无网络环境安装当前代码、执行pip check。
固定基础标签避免每次以上次更新镜像叠加新层；多个Worker继续共享一次构建的应用镜像。
初次部署或依赖契约变化只允许显式-RebuildDependencies使用原依赖构建流程，
成功后更新本地基础标签；下载hash失败仍停止，不自动绕过校验。

恢复验收预检与执行分离：最新90个成员来源复核及Worker保存baseline核验通过，
只恢复同一不可变预检，不隐式创建Run；费用确认、真实准确性签发及索引激活仍独立。

FieldPatternMatchingService在拒绝非法输出后通过组合根注入的最终Validator读取baseline决定，
仅为未通过字段添加待审异常，已合格字段不因可选模型建议无效而退化。
没有Validator的旧构造保持保守行为；当前来源、角色、竞争和所有硬门禁仍由同一Validator核验。
无效建议不生成模式匹配，baseline正确不能替代“实际案例模式应用”的发布证据。
已保存建议和历史Run只读，行为修复不自动将历史验收改成通过。

2026-10-15 FieldPatternMatchingService在Application边界按当前候选过滤复核字段定义，
Qwen Provider验证输入Schema后再次过滤；模式候选与复核候选分别使用cNN／rNN，
输出说明分别约束matches和selections，证据ID只能复制同字段当前观察引用。
CurrentEvidenceReferenceError通过固定分类码区分未知字段、重复引用、错误候选等拒绝原因；
Service只记录分类码，JSONL与限长诊断包保留该码，不保存回复、原值或错误ID。
旧契约可读取，输出仍需完整通过既有校验；不生成伪造模式，也不绕过准确性门禁。

2026-10-15 MemoryAccuracyValidationService.preview在构建source_facts时已完整核验成员，
保存前改用\_verify_status复核固定版本、活动目录、Gold及原件，不在同次请求再次扫描成员。
\_verify仍用于启动等授权边界并完整重读成员，预检不授权模式投影或签发。
共享前端预检超时后仅读取现有状态，核对索引、Gold和目标集合后恢复；
不匹配或未保存时保留输入并阻止启动，不自动重发POST。案例预检等待上限180秒。

2026-10-15 MemoryAccuracyValidationService.authorize_repaired_preview仅用于可信运维，
不新增公开API。经明确授权后按父预检唯一登记一次修复复验，保存可信操作者、
实际输出契约版本及允许次数1；新Run标记attempt_number=4，通用重试上限仍为3。
Queue Port新增completed_pattern_execution只读技术快照，Repository核验完成状态、
无审核／租约、已有结果及仅模式发送记录；三阶段及原预算不覆盖。
validation_recovery独立修复契约绑定全部父阶段摘要，Worker加载时重新核验，
baseline必须通过原Validator，人工改值、已有合法模式、值变化或版本变化均拒绝。
复验仍使用原Workflow和准确性发布Service，失败不追加，真实模式应用缺失仍阻止签发。

2026-10-15 上述单次授权复验已完成，正式Service签发后激活v3，90个成员均indexed。
索引激活与运行放行独立，旧运行引用无效时有效模式保持shadow；
未自动替换apply放行引用。见[执行交付](case-index-activation-2026-10-15.md)。

后续用户授权运行放行修正，配置引用改为已核验的新正式记录，API和Extraction Worker
有效模式apply、放行valid。CatalogAccuracyValidationService.status对已签发结果
直接核验正式对象，不重复执行\_assess；未签发仍走原准确性评估。
来源、版本及阶段漂移继续阻断，见[修正记录](case-index-release-fix-2026-10-15.md)。

2026-10-15 准确性来源复核通过DocumentArtifactService的ContextVar作用域共享
不可变内容，有界并发去重及32MB上限，作用域退出即释放；对象记录、准入和revision
仍逐次读取，不跨请求缓存资格结论。API独立类型化修复恢复响应兼容旧契约，
不改变执行权限或重试上限。见[超时诊断与修正](request-timeout-fix-2026-10-15.md)。
FieldSemanticCatalog只读作用域共享最多16个目录视图，退出前重读并比对批准别名、
目录有效性和活动版本；漂移阻断整次资格读取，不跨请求保留。
实际索引详情及验收状态均返回200，耗时分别29.70秒和30.63秒。

# 集中案例准备修订

## 本地模型进程内排队

`Settings → bootstrap.py → QwenRemoteClient → LocalRequestQueue`集中装配，
仅`openai_chat`与`openai_responses`启用。每个共享客户端固定一个执行位置，
整个逻辑调用及有限重试／退避均持有位置，最多32个等待者，等待及启动间隔合计上限120秒。
逻辑调用启动最小间隔默认2秒，未获准调用不开始模型记录、不预留持久化发送预算。
超时或取消释放名额；等待容量耗尽返回本地拒绝，不伪装成上游请求失败。
队列事件单独记录`queue_wait_ms`及`request_sent=false`，诊断区分
`queue_full`／`queue_timeout`；不写Prompt、业务值或凭据。
旧千问路径、Provider契约、Workflow、重试上限与业务门禁保持不变。
此限制不跨进程、不控制Cockpit内部上游重试；未部署且没有真实模型验证。
配置与验收范围见[实施记录](local-model-queue-2026-10-19.md)。

案例投影通过 `CatalogPublicationService.project_cases` 在写前严格核验快照，
再验证字段验收签发记录与目标目录、字段索引及租户一致，在可信隔离绑定中调用
`ExampleIndexProjectionService.project_pending`。各案例仍经过原来源模式与准入检查。
字段及案例投影写后调用 `read_status`，不重复全量扫描来源；只读进度不授予资格。
审核页面接收可选 `case_projection_counts` 并显示目标案例索引和失败数量。
确定性来源失败不会因刷新或再次投影而重置，恢复边界见
[案例投影超时修复](case-projection-timeout-2026-10-19.md)。

`bootstrap.py`向`CatalogPublicationService`注入现有`SourceRevalidationService`。
已签发字段组合固定隔离绑定，原活动合格成员使用保存OCR和视觉进行本地重验，
随后由`ExampleIndexProjectionService.prepare_sources`执行原来源校验。
`case_prepare_v2`及独立案例索引保存新报告，不覆盖旧阶段或历史事实。
开始案例验收后禁止迁移旧准备结果；已完成修订的重复操作只读取保存状态。

文本失败恢复由ExtractionQueue Port提供只读失败执行证明，Application校验
原绑定及完整Artifact，原Workflow恢复入口复用基线进入文本复核；
不新增节点、不把HTTP400纳入自动重试，保持显式提交、尝试次数及累计发送预算。
见[文本复核恢复记录](text-review-recovery-2026-10-20.md)。

发布进度的访问拒绝恢复入口由 Application Service 只读核验同租户失败 Run、
队列终态、单次 access_error 发送及无结果/审核任务后开放；前端另检查发布快照和
签发状态。人工费用确认复用既有 cost-confirmation 的 fresh_execution
与 resubmission_id 契约，重复提交复用同一身份，写入时重新核验原件、绑定和资格。
人工独立验收不限制累计验收次数或累计发送额度；Repository仅对同租户Run映射中已持久化的
manual-validation-resubmission-v1且execution_mode=fresh授权豁免累计上限，仍在原事务记录
发送计数、执行单次请求发送上限和保留原预算。普通恢复及其他Run继续执行原累计上限。
页面不因文本连接测试改写历史失败，也不自动发送模型；前后端须同步部署。

发布CLI的HTTP等待独立于服务端资格与模型预算，默认3600秒，允许30至7200秒；
超时保持未知状态，不增加重试、不重置阶段。已在执行的案例准备只读等待，
不通过延长客户端等待重复提交原操作。

案例检索区分封存投影的历史来源目录与未核验目录回退：前者经require_ready固定
manifest、成员报告和projection摘要后逐目录检查兼容性；后者仍限制3个来源目录。
本地检索ValueError且仅一次成功视觉、无后续发送或结果时，可显式预检复用完整基线；
原绑定、checksum、租户、动态授权和发布累计预算仍须重核验，不自动重试。

发布prepare、validation_preview和confirm_cost（包括已完成费用确认的幂等重入）
保留写前核验，响应使用read_status，不再为展示重复执行status中的来源资格和overview扫描。
SourceRevalidationService._scope并发读取独立的准入、结果、Run与文档；读取后仍执行
全部动态资格、保留期、目录、索引及证据摘要检查，依赖方向保持Application到Repository Port。

普通图片提取与独立验收复用同一视觉Provider及Chat Completions协议；固定Prompt只影响
文字和证据Schema，不切换生图接口。网关上游transport不等于项目SDK的stream设置，
对照证据与历史payload缺口见[403排查记录](vision-403-comparison-2026-10-20.md)。

CatalogPublicationService.prepare_cases由bootstrap注入既有ExecutionOptimizationService，
在单次准备范围内复用不可变证据；候选来源复验使用verification_batch合并同投影读取，
退出前重新核验，变化则拒绝完成阶段。准入、Run、文档及来源资格继续实时读取。
写前门禁不变，完成及幂等响应使用read_status；案例准备写请求显式timeoutMs=null禁用
前端计时器，其他API维持原预算。页面每10秒顺序读取保存状态，卸载或切换时忽略旧响应，
仅恢复当前可信列表中存在的上次选中记录；读取失败保留进度，绝不重发准备。
细节见[准备超时记录](case-preparation-timeout-2026-10-20.md)。
2026-10-20 21805e45…实际发布推进：既有准备Application完成来源复验，81条合格案例经投影Port全部写入候选索引，组合预览成功；Router→发布Application→组合验收Driver→既有提取队列执行首个组合Run。视觉Provider在113秒后收到上游502/server_is_overloaded，Run失败，文本未执行，签发及激活未调用。正式组合仍consistent且可用；未改变Entity、Workflow、依赖方向或历史事实。实际记录见[案例准备与激活](case-preparation-timeout-2026-10-20.md)。
