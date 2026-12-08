# Phase 0：项目事实检查与实施基线

日期：2026-12-07。状态：**已完成只读基线；停止，等待Phase 1继续指令。**
统一计划：[implementation-plan.md](implementation-plan.md)。进度：[progress.md](progress.md)。

## 1. 检查范围与证据等级

读取AGENTS、README、完整方案、架构、Schema、pyproject、相关Service／Domain／Repository、
Workflow图、前端页面／工作台目录、运维脚本、OCR Compose、迁移文件目录及已有OCR报告。
检查Git工作区及最后提交。没有上一阶段的本计划交付报告，本文件作为首个阶段交付。
此前OCR和性能工作是历史输入，不能冒充本计划阶段成果。

本轮不执行测试、构建、脚本运行验证、模型、容器／云操作、数据库读取或迁移。
结论限于静态代码事实；未测量准确率、审核率、人工耗时、SQL耗时及调用费用。
以下路径均相对项目根目录，服务路径前缀为`src/invoice_intelligence/application/services/`。

## 2. 架构与关键流程

- 固定Entity：`src/invoice_intelligence/domain/invoice.py::InvoiceExtraction`，18字段；Schema约束按invoice-schema文档，不改。
- 组装：`src/invoice_intelligence/bootstrap.py`集中创建Provider、目录、校验及治理服务。
- 依赖：Router调用Application Service，Service使用Ports及Domain，Infrastructure实现持久化和Provider。
- 图：`workflow/graph.py`登记prepare_document、extract_invoice、retrieve_correction_context、
  validate_extraction、request_human_review、apply_human_correction、persist_result、save_correction_memory。
  路由由已有Python条件决定，不能把说明性流程图当作应重写的固定顺序。
- 识取：`vision_extraction.py::extract/_add_ocr_evidence/_targeted_reread`处理原件、当前视觉、辅助来源和有限重读。
- 验证：`extraction_validation.py::validate`生成FieldDecision／ValidationSignal和整体路由。
- 审核、准入、发布各自独立；PostgreSQL保存事实，Milvus保存可重建投影。
- 恢复：现有租约、幂等、revision与Checkpointer；`infrastructure/checkpointing/fenced.py`及
  `infrastructure/persistence/extraction_fence.py`已有围栏，不重新建设任务系统。
- 部署：本机应用与服务器数据库、现有SSH通道；Compose分本地／受邀公网模式。
  `manage-intelligence.ps1`支持显式ComposeFile及离线update，OCR独立可选、restart=no。

## 3. 已有能力：保留与复用

| 任务号 | 已有事实及代码入口 | 后续处理 |
| --- | --- | --- |
| P0-01 | `workspace.js::workspacePages/taskDefinitions`已有16页和六类向导；App异步组件、KeepAlive、离开草稿保护 | P2只优化组织，不重造路由／状态库 |
| P0-02 | ExtractionWorkbench已有原件、字段、候选、定位、审核确认、租约、冲突重读；InvoiceEvidencePanel等组件存在 | P2基于现有交互补缺，不能称工作台未实现 |
| P0-03 | `null_semantics.py::normalize_extraction_nulls`规范完整NULL并保护人工字段；保留视觉证据与规则标记 | P1复用，不新增Entity字段或重写人工事实 |
| P0-04 | `domain/value_normalization.py::comparable_value`支持金额、日期、有限币种表达；名称比较单独版本化 | P1只补明确边界，禁止全局去符号 |
| P0-05 | `multi_source_ocr_comparison.py`过滤低分并区分视觉／辅助未决；`pdf_text.py`无坐标辅助；`extraction_validation.py`无OCR不强制印证 | P1静态回溯真实遗漏，不重复实施OCR迁移 |
| P0-06 | `review_presentation.py::present_review_request`已有primary_blocker、blocking_stage、next_action、dependency_fields及格式诊断 | P1复用摘要；不增加另一套分类系统 |
| P0-07 | `FieldSemanticBindingService.bind`已有精确候选、角色／负向条件、索引范围、检索和重排；FieldLabelMatchingBudget已存在 | P3审查快速路径适用条件，不创建新预算 |
| P0-08 | `FieldSemanticCatalog.read_scope`使用ContextVar快照并在退出时复核活动版本 | P3/P6不新建跨请求资格缓存 |
| P0-09 | `MemoryGovernanceService.decide_admissions_batch`限制1–100项、逐项revision、派生子幂等键和逐项结果；前端批量入口已存在 | P4只改分组及必要反馈，根子幂等契约须再详细核对 |
| P0-10 | catalog_governance、accuracy_publication、paired_index_publication已有治理／准确性凭证及受控组合切换 | P4保留Gold可选、field_only/paired及恢复边界 |
| P0-11 | offline_evaluation、memory_benefit_evaluation／summary、MemoryEffectiveness已有基线／漏斗／独立收益展示及泄漏门禁 | P5不能把当前三变体直接说成附件A/B/C，先核验可比因素 |
| P0-12 | ModelCallRecorder已有bind／reserve_request／record／link_human_decision；JSONL诊断已有入口 | P5/P6复用，不增加监控平台 |
| P0-13 | sqlalchemy_admission已有原子claim及skip_locked；业务事务与Checkpoint围栏已有实现 | P6/P7不重造队列或取消租约 |
| P0-14 | create_business_engine已有pool_pre_ping、连接／语句／池等待超时 | 无SQL证据不调池／加索引 |
| P0-15 | OCR Compose内部网络、只读模型、CPU/GPU共用服务位，启动脚本有限回退 | P7核对真实依赖后优化按需模式，不再验证设备成功性 |

## 4. 当前工作区与计划差异

基线HEAD为`2aea2d2`，main。8个跟踪文件已有未提交修改，详见progress。

- OCR可选化代码已在HEAD；历史测试报告记录3044后端／247前端，不能证明后来性能diff通过。
- `.data/ocr-adaptation-report.json`记录的是适配阶段，仍有api_worker_deployed=false；
  后续部署日志与架构记录已记载加载API及七Worker。它们是不同时间点，不相互覆写成本轮证据。
- Dashboard三路滚动读取、准入并行／去重复、预览复用、任务恢复不等health、索引健康独立展示，
  以及Worker私有静态缓存已存在未提交diff；P6应认领检查，不再实现一次。
- configure.py首次创建Access应用及邮箱策略缺省24h；现有云配置24h以此前读回记录为据，非本轮云核验。
- `INVOICE_INTELLIGENCE_SOLUTION.md`开头仍有“未部署”历史描述，与后续部署记录不同；
  P8按时间与范围收口，不能用旧说明认定OCR改动完全未部署。
- 计划P5的A/B/C比较与现有`vision/vision_ocr/vision_ocr_memory`三变体不是相同实验。
  只改标签会造成错误归因；必须固定唯一比较因素，有需要改变视觉Prompt时明确离线回放局限。
- 现有Readability仅readable／partially_readable／unreadable／missing，缺失四分类没有被明确证明。
- 部分docs/tests被.gitignore忽略，已存在本地文件不等于可由远程clone恢复；提交需另行授权。

## 5. 主要风险与证据

| 编号 | 事实／风险 | 证据与处理 |
| --- | --- | --- |
| R1 | null的“正常缺失”尚不能安全自动放行 | `_decide_field:628`使用current_json非空或人工确认；Readability.MISSING不能证明不存在。保留门禁，先优化分类与集中确认 |
| R2 | 一个缺失字段可有多条失败信号，原因展示可能重复 | field_presence与vision_readability分别失败；聚合取最小分数而非累加，`_issues`按code/message/path去重。因此不能称重复扣分，但可以合并用户操作提示 |
| R3 | 编号连字符空格并未在共享比较键中等价 | `comparable_value(kind=identifier)`仅strip；review_presentation的whitespace诊断只提示、不裁决。按具体字段限定处理，不扩大成全局忽略空白／大小写 |
| R4 | 人工确认在验证层绕过视觉／辅助信号是既有事实语义 | `_decide_field`人工分支与实际提交／来源门禁分属不同层；后续不能为省事将模型null伪装成人工确认，也不能仅依据这一分支认定所有提交无校验 |
| R5 | 精确命中不等于已经无远程成本 | `bind:413–468`命中候选后在有效活动索引路径仍进入embedding；是否可提前返回必须复核负向／上下文／竞争，不能无条件短路 |
| R6 | 旧工程成绩不覆盖现有未提交性能代码 | 用户禁止本轮测试／构建，尤其异步竞争、私有缓存及部署指纹需后续授权验证；不假称线上变快 |
| R7 | 公网启动会检查源码指纹 | preflight.py检查前端与Worker部署摘要；当前diff未发布时可能拒绝新启动。不能绕过它或静默更新检查点 |
| R8 | 多库备份和按需停止的实际恢复能力本轮未知 | 只读配置不能证明一致快照、可关闭组件或生产恢复；留给P7条件性任务 |

没有本轮证据表明越权、错误放行或租约失效等阻断缺陷已被实际复现。
以上是可定位的逻辑风险与待核实边界，不虚构故障率或生产故障。

## 6. 各阶段真实修改入口与取舍

| 阶段 | 真实入口 | 取舍 |
| --- | --- | --- |
| P1 | extraction_validation.validate/_decide_field/_vision_signals/_field_route、null_semantics、domain/value_normalization、review_presentation | 优先缺失语义与摘要；只在充分依据下改路由 |
| P2 | ExtractionWorkbench、extractionReview、dataPresentation.fieldPresentation、InvoiceEvidencePanel、App、workspace、useTaskPage | 保留16页与深链；导航合并属于展示组织 |
| P3 | field_semantic_binding.bind、field_semantic_catalog.read_scope、vision_extraction._targeted_reread、ModelCallRecorder | 快速路径／重复调用仅在范围明确后实施 |
| P4 | memory_governance.decide_admissions_batch、catalog_governance、paired_index_publication.activate/rollback、MemoryAdmissions、FieldSemantics | 批量及Gold解耦已有；只补减负展示与实际缺口 |
| P5 | offline_evaluation、memory_benefit_evaluation.run_case、memory_benefit_summary.summarize_paired_judgments、MemoryEffectiveness、ModelEffectiveness | 不另建平台，不把召回／应用说成正确收益 |
| P6 | 当前4页性能diff、Worker privateStaticResponse、database.create_business_engine、已有观测 | 保留未验证状态，无SQL证据不改索引／连接池 |
| P7 | manage-intelligence、Start/Stop-InvitedPublicAccess、ensure-invoice-ocr、compose*.yml、bootstrap | 只研究真实依赖下的轻量模式；迁移／拓扑调整暂缓 |
| P8 | README、architecture、统一计划和逐阶段报告 | 清理描述漂移；Git／部署另获授权 |

## 7. Phase 1具体实施计划

仅在用户明确继续后开始；执行前重新读统一计划、本报告、工作区与下列文件。

| 编号 | 工作与技术方案 | 文件／影响范围 | 完成与验收要求 |
| --- | --- | --- | --- |
| P1-01 | 为已有信号建立硬冲突／证据不足／辅助提示清单，定位实际路由消费者 | extraction_validation、review_presentation、reviewed_source_validation、API presenter | 记录每条保留或调整的依据；不直接删除field_presence |
| P1-02 | 复用已有reason及诊断，优先展示“缺失待确认／当前不可读”；无证据时不标成正常缺失或不适用 | review_presentation及已有响应／前端消费契约 | 不加Entity字段，不将模型null当不存在；安全条件不足则暂缓自动分类，采用明确人工确认 |
| P1-03 | 核查NULL、Decimal、日期现有规则；只为已明确授权的连字符两侧排版空白补限定比较键 | domain/value_normalization、multi_source_ocr_comparison及相关比较消费者 | 保存原文、前导零、大小写和符号；连续空格、真实异值与边界样本列清单；未批准币种映射不新增 |
| P1-04 | 对可选OCR主／legacy／保存回放路径做静态调用链审计 | vision_extraction、multi_source_ocr_comparison、extraction_validation | 复用现有实现；只补证实遗漏，不提高视觉权重掩盖冲突 |
| P1-05 | 整合同一字段的提示和金额依赖，保留全部技术信号及来源，提供一个可执行主原因 | review_presentation、已有FieldDecision/ValidationSignal API展示 | 合并说明不改变决定；真实冲突优先，推荐动作不虚构已完成状态 |

进入条件：无需真实模型或新基础设施；不修改Schema、权限、数据库、Graph或默认调用预算。
若实现改变了路由而缺少独立证据或授权验证，应保持原门禁／暂缓该项，明确工程验证待授权，不能给出通过结论。
待验证场景应覆盖空值文字／真实缺失／不可读、编号前导零及连字符差异、金额／日期等价、
视觉歧义、OCR低分／离线／真实冲突、PDF无定位、人工事实与来源竞争，以及历史响应兼容。
这些是后续待授权验证要求，本阶段未生成或运行测试。

## 8. 实际修改、影响、验证与回退

本阶段仅保存统一附件计划、新增progress与本报告、为README及architecture增加计划入口，并按用户明确要求写入个人记忆更新说明。
Schema／Workflow／权限／迁移／运行依赖／模型调用均无变化；未碰已有业务diff。
已执行：文件读取、Git只读状态与差异检查、人工静态逻辑追踪、已有报告阅读。
未执行：pytest、前端测试、构建、OCR或模型调用、运行性能与业务验收、容器／云／数据库操作、提交推送部署。
回退仅限本阶段新增计划文件和入口段落；保留历史源码及所有既有用户修改，不进行git reset或全库回滚。
下一阶段：P1，收到明确继续指令后按P1-01开始；本轮到此停止。
