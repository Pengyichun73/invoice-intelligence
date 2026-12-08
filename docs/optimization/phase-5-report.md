# Phase 5：记忆收益与低成本评估

日期：2026-12-07。基线：main，HEAD `2aea2d2e4bec1cd866517fecf48929aa7e8396ed`。
依据：[统一计划](implementation-plan.md)、[Phase 4交付](phase-4-report.md)、[进度](progress.md)。

## 1. 状态与进入条件

用户明确开始Phase 5。本阶段有展示及设计任务，无需调用模型或读取真实票据即可实施。
**现有能力静态核对、证据分层与指标口径展示已编码，最小对照设计完成；真实评分与工程验证未执行。**
没有证据证明当前存在满足独立性要求的可执行样本集，本轮不读取数据库确认，不使用历史样本数冒充当前覆盖。
不依赖前阶段暂缓的自动缺失分类、编号等价或精确别名短路。所有已有未提交修改保留。

## 2. 任务与实际处理

| 编号 | 已完成部分 | 未完成／暂缓 |
| --- | --- | --- |
| P5-01 证据分层 | 新增只读MemoryEvidenceSummary，区分窗口非空召回、评估字段组重读应用、正确字段净差、独立正确改善／有害变化及Unknown | 当前汇总缺少完整Used、逐项前后值变化与独立参考来源；Verified Helpful／Harmful不伪造数量，不宣称已证实 |
| P5-02 最小对照 | 完成A/B/C、L0–L3低成本复用及模型费用边界设计，见evaluation-design | 未新增A/B/C执行器或运行模式，不把vision／vision_ocr／vision_ocr_memory改名冒充；未执行历史回放或生成对照 |
| P5-03 泄漏防护 | 静态核对checksum、重复原件、索引来源重叠、评估集合排除、checkpoint版本，以及offline训练／评估文档与模板隔离 | 重扫／渲染归属、供应商分组、未见模板与知识发布时间未核验，不能称完整独立泛化 |
| P5-04 核心指标 | 复用配对及离线报告，显示已有计数和分母，缺失指标明确未知；校正helpful命中、非空准确率及缺失分类文案 | 整票准确率、完整评分覆盖、主动审核时长、全部正向／有害变化等无充分数据，不推算；未运行评分或调用成本测量 |

## 3. 代码事实与复用依据

- MemoryBenefitEvaluationService保存的视觉基线绑定tenant、document、job_id、checksum、版本及策略；不支持新job无条件复用旧基线。
- MemoryBenefitBatchService检查冻结Gold、checksum、数据摘要、索引内容及runtime版本；评估前排除当前集合文档与checksum；checkpoint成功才复用。
- summarize_paired_judgments要求同一原件、模板、版本及完整18字段判定；同图重叠被标为diagnostic_only，不是泛化收益。
- MemoryEffectivenessService只读API没有暴露全部内部计数；funnel_counts／skip_reason_counts虽存在响应可选字段，当前_metrics_payload没有转出，不能假定前端一定收到。
- OfflineEvaluationService已有frozen dataset、suite、可信租户、document/template隔离、expected_memory_effects及可审计计数；复用而不新增评估平台。
- Offline field_accuracy只统计预期非空字段；missing_recognition_accuracy比较缺失分类是否一致；helpful指标是前K命中预标注记忆，不等于生成改善。
- ModelEffectiveness已有实际逻辑调用／尝试、Token与配置单价估算展示，不新增全局监控或按比例分摊未知费用。

## 4. 修改清单与数据流

| 文件 | 修改与入口 | 影响范围 |
| --- | --- | --- |
| frontend/src/components/MemoryEvidenceSummary.vue | 新增小型只读展示组件；接收overview／run／scenarios；仅在已完成且run_id一致时展示配对事实；字段组重读计数只加总唯一field_path且计数完整的已返回组 | 不请求API、不执行评分、不改变服务端收益门禁；未知不补零，窗口与批次不混用 |
| frontend/src/views/MemoryEffectiveness.vue | 接入摘要、模型费用与离线报告入口；refresh／queryRun增加读取代次隔离，并以scenarios标识读取运行；现有配对登记增加目标／费用确认、忙碌与网络／5xx未知保护 | 查询仍为原只读API；不会在挂载、刷新或查看指标时登记任务。登记未知时只提供现有后台任务入口，不自动重发 |
| frontend/src/views/EvaluationResults.vue | 显示已有分子／分母，避免从比例反推；澄清预标注helpful／misleading与非空／缺失分类口径；查询代次隔离 | 保留原指标键、计算、suite、晋升门禁和API，当前方案／分组对应原返回计数 |
| docs/optimization/phase-5-evaluation-design.md | 最小对照、历史回放边界、泄漏台账及指标定义 | 设计文档，不等于新执行器已实现 |
| README.md、docs/architecture.md、progress及本报告 | 当前状态、未实现与下一阶段 | 不覆盖历史执行证据 |

数据流仍为Vue → governanceApi → 原MemoryEffectiveness／MemoryGovernance／Evaluation服务 → 现有Repository。
本轮只扩展前端消费与说明，不改Entity、Schema、公开API、Port、Repository、数据库或Workflow。
没有新的依赖、后台任务、模型、缓存或硬件要求。

## 5. 操作与结果边界

只查看报告与运行事实不调用模型。已有评估登记入口仍是可能收费的原配对任务，不是新的A/B/C。
点击登记前固定本次文档ID列表和索引选项并显示费用边界；提交期间阻止重复点击。
网络／5xx不能证明未登记，当前组件会话内阻止再次创建；须在原后台操作查询，不新增任务重试。
不宣称前端取消意味着服务端回滚，也不承诺登记幂等覆盖所有跨刷新情形；服务端原约束保持。
本轮未实际点击、登记、查询后台业务或运行任何评估。

独立正确改善与有害变化目前只展示证据不足／风险提示；已有server benefit_status按原契约呈现并标明服务端门禁。
新摘要不会把diagnostic_only、单标注、未评分、争议或重叠事实变成独立收益证明。
已冻结参考可以复用，但本轮没有确认其当前可读性、版本与独立来源，不要求用户重做全部Gold。

## 6. 实际检查与待授权验证

已执行：计划／前阶段报告／Git阅读，评估服务、API／Presenter契约、计数公式、基线复用和前端模板静态核对。
未生成／修改／运行测试，未构建、lint／编译、浏览器操作、模型／OCR、容器、数据库、迁移、云写入、提交推送或部署。
Git diff --check未报告空白字符错误；新摘要组件未跟踪，阶段文档仍受现有忽略规则影响。
该检查仅检查差异空白，不证明Vue编译、计数或链路通过。

待授权验证（仅列清单，未生成测试代码）：
1. 无报告、未完成、同图重叠、单份标注、覆盖不足及run／scenarios编号不一致时不伪造收益。
2. 缺计数与真实0的区别、字段重复分组、不同K／方案／桶、缺分母及零分母。
3. helpful／misleading命中不等于生成改善；corrected_wrong_auto_passes不等于值已纠正。
4. 并发查询迟到响应不串用版本；关闭页面后不显示迟到结果。
5. 登记取消前零写入，确认后仅原API一次请求；超时／5xx不自动重发，未知不会显示旧任务为新成功。
6. 双主题、窄屏、键盘与长技术引用。正式业务评分另需执行设计中的参考与独立性门禁。

## 7. 剩余风险与回退

- R1／R3／R9及所有前阶段未验证代码保持；未经验证不能把旧OCR潜在宽松比较带来的变化算作收益。
- 没有新的业务准确率、独立泛化、实际费用节省或主动审核耗时结论。
- 新A/B/C执行器、完整逐项Used／Changed／Verified收益、供应商／重扫／时间切分证明未实施或核验。
- 部分历史API可选计数有默认值，不能只凭零值推断参考独立性；新摘要不据此批准收益。
- 未知任务保护在当前会话中，不是持久化任务账本；需原后台操作与审计确认。
- 相关docs受现有忽略规则影响，磁盘保存不等于远程持久化；没有更新部署指纹或绕过预检。

回退：移除MemoryEvidenceSummary及其接入，撤销本阶段MemoryEffectiveness、EvaluationResults的对应差异及文档记录。
不回退前面阶段、性能或公网未提交修改；无业务数据、数据库、索引或历史参考回退。

下一阶段Phase 6须先认领已有性能diff与剩余风险，只实施有源码依据且满足条件的部分；实际测量仍需授权。
本阶段停止，不自动开始Phase 6或补跑真实提取／评估。
