# Phase 1：验证信号与审核误报优化

日期：2026-12-07。基线：main，HEAD `2aea2d2e4bec1cd866517fecf48929aa7e8396ed`。
前置：[统一计划](implementation-plan.md)、[Phase 0交付](phase-0-report.md)、[进度](progress.md)。

## 1. 阶段状态

**受授权范围内的静态审计与展示修改完成；自动裁决两项条件性暂缓，工程／业务验证未执行。**
本轮到此停止，不自动进入Phase 2，也不声称审核率、误报率、准确率或耗时改善。

| 任务号 | 状态 | 实际处理与依赖 |
| --- | --- | --- |
| P1-01 信号审计 | 已完成静态审计 | 形成下列矩阵，保留原分数与路由；旧Provider宽松比较另列风险R9 |
| P1-02 缺失语义 | 展示部分已实施，自动分类暂缓 | 明确空值未确认／报告不可读；正常缺失与不适用仍由人工核对，不新增四种业务状态 |
| P1-03 格式等价 | 复用既有规则，连字符只增加展示诊断 | 新比较提示键不接入自动通过、来源资格、Gold或既有共享比较键；运行等价待授权验证 |
| P1-04 OCR/PDF | 已存在，无需重复实现 | 主Provider、legacy、保存回放、比较和指标路径已静态追踪；本轮不更改Provider或阈值 |
| P1-05 异常摘要 | 已实施，未运行验证 | 复用primary_blocker／next_action／evidence_summary；保留原始候选、原因及规则 |

阶段进入前8个跟踪文件的未提交改动完整保留；本轮仅增加四个源码文件的必要修改和文档记录。
不把已有性能diff、Access24h或此前OCR迁移重新记为本阶段开发成果。

## 2. 信号与消费者审计

源码：`src/invoice_intelligence/application/services/extraction_validation.py`。
`validate`汇集Schema、视觉、OCR、质量、Provider异常及业务信号；`_decide_field`生成FieldDecision。
`_field_route`取非分辨率信号的最小分数并检查失败／警告，整体由`_overall_route`汇总。
规则不是简单累加扣分；同一缺失产生多条失败是多依据，不应通过删记录伪造分数改善。

| 信号族 | 实际含义与路由 | 本轮处理 |
| --- | --- | --- |
| schema_validation | 结果结构或字段范围错误，进入审核 | 保留，操作说明优先提示结构问题 |
| field_presence | 非空或已有人工确认才通过；nullable不表示自动接受空值 | 保留原presence_passed表达式、阈值和路由，只改说明 |
| vision_readability | 部分可读为warning，其余不可读／missing失败，仍审核 | 保留；不把模型missing解释为正常缺失 |
| vision_candidates | 明确候选与无歧义要求；金额同值多表达有原有解析例外 | 保留；操作说明不允许任选候选 |
| vision_evidence_presence | 缺少直接视觉证据 | 保留；无证据的空字段优先解释为空值待确认，不要求凭空重选OCR框 |
| image_clarity | 图像质量辅助于逐字段判断，但当前仍可路由审核 | 本轮不改阈值，不把低分辨率与低清晰度混同 |
| image_resolution | 低分辨率是warning，但评分、路由与issues明确排除该rule | 已实现非强制阻断，不重复更改 |
| ocr_multi_source_comparison | 无OCR／纯视觉且不要求审核时无失败信号；真实冲突保留 | 复用当前可选化实现，不提高模型权重 |
| ocr_vision_consistency | legacy兜底最大模糊相似度；详见R9 | 不在无验证授权时改变历史判定，须后续优先核实 |
| current_field_association | 仅已接受且有真实坐标的非PDF OCR参与；当前关联与竞争校验 | 保留，不以同义名分数替代来源 |
| amount_group_current_evidence | 三项金额独立视觉值、实际关联及辅助冲突的联合要求 | 保留；改为联合核对说明，不伪称单字段已验证 |
| business_rule.amount_total_consistency | 缺项或金额＋税额不等于合计时失败 | 保留Decimal、原tolerance与真实勾稽门禁 |
| format.date/currency/identifier | 原有类型校验，不新增枚举、必填字段或映射 | 复用，不扩大业务定义 |
| provider_anomaly.* | 逐字段记录Provider问题；人工事实分支按既有契约处理 | 不自动删异常、不伪造人工来源 |
| human_confirmation | 表达明确人工事实，由审核服务控制提交与来源边界 | 保留；不将AI空值伪装成人工确认 |

`_issues`按code／message／field_path去重；本轮不删技术信号。
消费链：已有Workflow生成ReviewRequest并保存 → API presenter及reviews路由调用
`present_review_request` → 已有ReviewFieldResponse → 前端`dataPresentation.fieldPresentation`。
Workflow、ReviewRequest持久化结构、API字段定义均未修改；新增摘要装入现有可选JSON字段。
独立来源资格由reviewed_source_validation及source_evidence_resolution继续检查，不受展示提示键影响。

## 3. 新旧行为对照

| 场景 | 原行为 | 当前代码行为 |
| --- | --- | --- |
| 当前null且无明确证据 | 笼统“字段缺失”，可能又提示缺视觉关联 | “当前为空、是否缺失／不适用尚未确认”；原待审仍保留 |
| 原验证记录明确unreadable或partially_readable | 缺失与可读性消息分散 | 优先说明报告不清，不能当正常缺失；无法判断时保持待审 |
| 只有编号ASCII连字符两侧水平空白不同 | 通用来源冲突／空白差异 | 限定字段提示“连字符排版空白差异”，原冲突和人工确认要求不变 |
| 金额组等待其他字段 | 容易显示“本字段来源已核实” | 改为“金额组需联合核对”；只列其他实际缺失／冲突类规则，不因共同勾稽规则互相循环等待 |
| 保存审核任务没有摘要 | 前端逐条组合原因 | 在已有可选evidence_summary中补版本、空值确认状态、来源类型、候选数量和原规则清单 |
| 已有摘要或明确passed展示 | 可能重新归类 | 既有非空摘要保留，明确passed项不重新生成待审展示 |

缺失分类的边界：
- “正常缺失”和“不适用”：仅提供人工核对指引，不从nullable或模型null自动推断。
- “是否存在未知”：当前值为空且尚无确认时显示unconfirmed。
- “报告不可读”：只依据已保存的原验证消息，不声称已经证明原件确实存在该字段。
- 旧消息格式不匹配时回到未知，不通过中文自由文字猜测四分类。

展示摘要不含新复制的原始发票值或完整OCR。候选、来源、原因仍在原字段中可查。
`requires_review=true`限该待审核请求的展示摘要，不是新的业务状态或自动审批规则。

## 4. 格式规则与兼容

保留`NORMALIZATION_VERSION=field-value-normalization-v1`及原`comparable_value`行为。
完整NULL、Decimal金额、当前日期解析和有限币种括号表达均复用，不扩充币种字典。
新增`identifier_layout_hint_key`与`identifier-hyphen-layout-hint-v1`仅供审核Presenter识别提示：

- 仅6种既有编号字段白名单。
- 仅ASCII字母／数字之间的ASCII `-` 两侧空格、Tab、NBSP、全角空格。
- 含换行时不生成提示键；不删除连字符，不合并其他内部空白。
- 保留前导零、大小写、斜线、其他Unicode符号及原始字符串。
- `AB - 001`与`AB-001`可出现排版提示；`AB001`、`ab-001`、`AB-1`等仍不同。
- 它不接入multi_source比较、来源校验、semantic_text_review、Gold或持久化值，不能自动消除冲突。

这是一项明确收窄：用户允许处理排版等价，但本阶段无工程验证授权，不能静默改变广泛使用的来源比较契约。

## 5. OCR/PDF调用链检查

| 路径 | 静态事实 | 决定 |
| --- | --- | --- |
| PaddleX新观察 | paddlex_http._parse_response在输出前按min_score过滤，原响应数组／坐标检查仍有 | 已存在，复用 |
| legacy Provider | vision_extraction._add_ocr_evidence过滤已评分观察，未评分按明确旧兼容保留 | 不改兼容；未评分不是通过质量阈值的证明 |
| 保存OCR回放 | extract读取已存观察并做几何核验，再经raw_results质量策略和集中比较 | 原件／快照损坏不能作为普通OCR离线吞掉 |
| 集中比较 | filter_result及_available/_raw_observations过滤；辅助绑定未决与视觉本身未决区分 | 本轮未调整 |
| 真实OCR异值 | accepted来源与视觉不一致仍生成CONFLICTING／review_required | 保留 |
| PDF | PdfTextLayerOCRProvider无坐标／无模型分数；比较只增加现有视觉文字支持 | 不作为定位，不产生新字段值 |
| 效果统计 | memory_benefit_evaluation排除PDF计算ocr_healthy，单列pdf_text_available | 已存在，复用 |

上述是静态调用关系，不是OCR运行或GPU／CPU成功性证明。

## 6. 实际修改清单

| 文件 | 修改内容 | 原因与影响 |
| --- | --- | --- |
| src/invoice_intelligence/application/services/extraction_validation.py | field_presence说明及_user_action优先级 | 修改新审核请求的人类说明，不改分数／规则／路由 |
| src/invoice_intelligence/domain/value_normalization.py | 展示专用编号提示键与独立版本 | 有界识别连字符空白，不影响既有比较契约 |
| src/invoice_intelligence/application/services/review_presentation.py | 空值／报告不可读主原因、连字符提示、金额依赖与可选摘要 | 旧任务读取时的展示增量；原记录不回写 |
| frontend/src/views/dataPresentation.js | 新原因中文标签、金额组保守文案 | 对接已有Presenter字段，不增加页面／写请求 |
| README.md、docs/architecture.md | Phase 1状态及入口 | 明确未验证、未部署 |
| docs/optimization/progress.md、本报告 | 状态、依据、风险及交付 | 防止上下文切换重复开发 |

没有更改InvoiceExtraction、Graph节点／路由、权限、租约、幂等、Schema、数据库／迁移、默认模型调用或运行依赖。
主要维护成本是少量展示规则；不引入新状态枚举、后台服务或表。

## 7. 验证状态与剩余风险

已执行：源码／契约阅读、Git差异阅读、手工静态分支核对与调用关系追踪。
未执行：测试生成或运行、Ruff／编译／构建、自动化验收、真实发票／模型／OCR、容器、云写入、数据库及部署。
引用前阶段测试成绩不能证明本轮通过；不输出本轮“测试通过／代码可运行”的结论。

| 风险 | 当前处理 |
| --- | --- |
| R1正常缺失与不适用缺少可靠证据 | 原缺失门禁保留；本轮不自动放行 |
| R3连字符提示与正式比较尚未统一 | 明确只供展示；正式等价需授权验证后决定，不能只改版本标签 |
| R6异步性能diff未验证 | 原有未提交diff保留，本阶段未改它们 |
| R7启动指纹与未发布代码差异 | 本阶段不更新部署检查点，不绕过预检 |
| R9旧OCR兜底宽松相似度 | `_ocr_signal`经去符号／casefold后取最大相似度，可能容忍不同编号；尚无运行复现。变更会影响历史判定，作为后续授权验证的优先风险，不宣称已修复 |
| 展示兼容与中文消息解码 | 旧可读性消息缺少结构化字段，无法识别时保守回到未知；摘要及标签仍需工程回归 |
| 文案影响快照／精确断言 | 保存的新消息可能影响按完整说明比较的历史工具或测试；未执行验证，发布前需核对 |

后续待授权场景清单（只是验收要求，未新增测试代码）：
1. NULL／null／普通NULL-05及人工字段保护；当前null不自动通过。
2. 未记录可读性、明确missing、unreadable、partially_readable及原文存在／不适用的人工确认。
3. 连字符两侧水平空白、前导零、大小写、去连字符、斜线、换行与非ASCII横线边界。
4. Decimal同值金额、歧义日期、原币种表达；不得改变原共享比较键。
5. 来源／角色冲突与空值并存时，真正冲突仍优先。
6. 金额缺一项、同组共同勾稽失败、真实各字段冲突，不循环等待，不声称已核验。
7. 原evidence_summary、旧任务、重复Presenter读取、明确passed项的保留。
8. OCR离线／低分／绑定未决／实际异值及PDF无定位；旧OCR编号宽松比较单独复现。

## 8. 回退与下一阶段

回退范围限本轮四个源码diff及相关文档段落；不回滚其他页面性能、Access24h及旧OCR修改。
无数据库或原始事实变化；Presenter读取时生成摘要，回退后旧审核事实、候选、原因仍完整。
未部署，无需也不得自动操作运行容器恢复。

建议下一阶段为Phase 2的展示／交互部分，必须先读取本报告及剩余风险；不得依赖“已自动识别正常缺失”或“连字符已自动放行”。
R9保持优先验证项；未另获验证授权时，不能将需要改变自动判定的工作伪装为纯展示优化。
用户明确继续后再进入下一满足条件的工作；若要求正式统一等价或路由，先处理对应证据与验证门禁。
