# Phase 4：可信记忆准入与发布减负

日期：2026-12-07。基线：main，HEAD `2aea2d2e4bec1cd866517fecf48929aa7e8396ed`。
依据：[统一计划](implementation-plan.md)、[Phase 2最新实施交付](phase-2-report.md)、[Phase 3](phase-3-report.md)、[进度](progress.md)。

## 1. 状态与范围

用户明确开始Phase 4。本阶段存在待完善的前端任务，不重复建设已有治理服务。
**现有链路静态核对及前端减负已编码；工程／业务验收未执行。**
阶段进入前已有各阶段后端、工作台、性能及公网未提交修改，全部保留，本轮不部署也不更改当前运行环境。
不依赖自动正常缺失、编号自动等价或精确别名检索短路；R1／R3／R9继续保留。

## 2. 原能力与任务取舍

| 编号 | 实际依据与现有能力 | 本轮决定 |
| --- | --- | --- |
| P4-01 知识候选 | reviewed_example_generation依据明确人工决定区分confirmed_correct／corrected／confirmed_incorrect，绑定来源事件、可信租户、Schema／目录和指纹，初始准入pending；admission_alias_learning仅从满足限定条件的approved confirmed_correct案例中查找唯一有效映射；field_alias_learning已有候选支持及上下文治理 | 复用，不让每次审核重造候选；不放宽到所有修正或负例。普通值错误不证明标签是负向规则，定位经验也需原件位置来源，未新增自动推导或模型请求 |
| P4-02 批量准入 | MemoryGovernanceService.decide_admissions_batch要求治理权限、1–100条唯一ID及逐项revision，按根幂等key派生子key，逐项调用decide_admission并返回独立结果；单项仍校验状态、质量、冲突和审核事实 | 保留后端，仅补前端分组、确认快照与结果恢复 |
| P4-03 发布摘要 | catalog_publication已有preview的previous／added／retained／removed／conflicts，status已有overview、prepare／case_prepare、source_report、治理检查与原因；field_only与paired及配对补偿已有 | 聚合只读摘要，不新增API或重新实现发布；不伪造不存在的统计 |
| P4-04 重复与失效 | reviewed_example_generation与sqlalchemy_examples已有租户指纹、source_feedback／source_event关联；governance有禁用案例／Schema失效及投影失效；field_patterns核对当前结果、checksum、来源修订和审核事实；paired_index_publication有单写入者和补偿 | 仅静态核对复用，不改event_id／fingerprint或来源资格，不重写历史事实；没有运行证据证明全部恢复分支已通过 |

候选边界：本阶段不新增自动负向别名、上下文或定位经验推导。现有人工标注和治理入口保留。
“已审核”不等于“已批准”；“已批准”也不等于已发布或来源此刻可用。

## 3. 实际修改

| 文件 | 修改 | 影响范围 |
| --- | --- | --- |
| frontend/src/views/MemoryAdmissions.vue | 按document_type、schema_version、catalog_version、field_path、label_type、status及source_evidence_status对当前页分组；显式选择本组；跨组禁止共用批量原因；确认框固定ID／revision清单，提交前核对当前页快照 | 只组织当前页已返回候选；不宣称同组即符合批准条件，最终仍由服务端逐项判断 |
| 同上 | 逐项结果明细；已知失败成功重读后保留本页可操作选择；网络／5xx与批次内不确定错误记录为结果待确认，阻止对应记录再次提交，提供显式读取原记录 | 不自动重发整批，不将读取失败、修订未变化解释为未保存；修订／状态变化仅解除陈旧目标限制，不证明原操作成功 |
| frontend/src/components/PublicationSummary.vue | 新增小型展示组件，消费原有preview／status／overview；显示范围、发布依据、活动／目标版本、规则明细、准备时合格数量、阶段依据及切换前引用 | 无请求、写入或新业务状态；未知事实有明确说明 |
| frontend/src/components/CatalogMergePanel.vue | 在已有预览结果中复用摘要，新增只读overview prop | 不改预览digest或创建契约 |
| frontend/src/components/CatalogPublicationProgress.vue | 在已有进度中复用摘要 | governance与旧accuracy流程均可查看，不替代原成本确认及阶段操作 |
| frontend/src/views/FieldSemantics.vue | 将已有publication.overview传给预览面板 | 不增加API读取 |
| frontend/src/components/GovernancePublicationProgress.vue | publication_id、digest、阶段或版本失效标志变化时关闭旧切换确认 | 用户须重新打开确认，不自动激活或回滚 |
| README.md、docs/architecture.md、实施进度与本报告 | 同步当前状态、依赖及未验证边界 | 不将代码完成记为运行通过 |

## 4. 操作与数据流

```text
现有准入分页API
  → 当前页同类分组（默认不选）
  → 用户选择同组／逐项选择
  → 固定候选ID、revision清单及明确原因
  → 原批量准入API → 原Application Service逐项治理与审计
  → 逐项结果 → 重读当前记录
      ├─ 成功：显示服务端确认
      ├─ 已知失败：仅保留本页可操作项供重新判断，不自动重试
      └─ 未知：当前会话阻止重发，用户显式读取原记录

原发布preview／status／overview
  → PublicationSummary只读展示
  → 原准备、投影、治理检查、显式切换、恢复／回滚流程
```

原批量API、根／子幂等、revision、权限和独立审计保持。
确认框打开后选择受限；分页／筛选刷新导致候选缺失或版本改变时，不发送陈旧批量命令。
部分失败不撤销已成功的独立决定；公共原因不能覆盖质量、来源、角色或未解决冲突。
现有发布来源重读、禁止field_only隐式关闭已有案例记忆、配对补偿和write-once均未修改。
不修改InvoiceExtraction、Workflow节点／路由、Application Port、Repository、数据库或迁移。

## 5. 摘要真实性边界

- 活动版本来自最近返回的overview，不声称当前实时仍有效；来源检查以实际服务端操作为准。
- 新增、保留、待移除直接使用服务端明细；接口没有独立modified列表，不推算“修改”。移除仍受现有门禁，不能因摘要显示而执行。
- 合格数量来自case_prepare.source_report.eligible_count，是准备时事实；未返回不记为零，field_only不适用。
- preview.conflicts仅是当前预览冲突，不能当作全租户未解决记忆冲突总数。
- 治理检查记录不等于准确性通过；本轮没有Gold评分或准确性结论。
- 快照previous只提供切换前版本与发布引用。未调用额外接口确认其保留期、投影及来源，因此不标成“当前可用回退版本”。
- 治理结果未知保护只在当前组件会话内存中，不是持久化执行账本；服务端原revision与幂等仍是最终边界。
- 记录修订变化可能来自其他授权操作；页面要求核对最新决定和审计，不宣称本次请求一定成功。

## 6. 实际检查与待验证事项

已执行：读取计划／前阶段交付／Git工作区，核对API响应、批量服务及来源／候选／发布代码，人工检查模板和差异。
未生成、修改或运行测试，未构建、lint／编译、浏览器验收、模型／OCR调用、容器、数据库、迁移、云操作、提交推送或部署。
Git diff --check未报告空白字符错误；已确认新摘要组件为未跟踪文件，报告、进度及架构文档受现有忽略规则影响。
静态检查不能证明Vue编译、权限或操作链路通过。

待授权验证清单（未生成测试）：
1. 默认未选中、同组选择、跨组说明、分页／筛选及空页；长技术编号、双主题与窄屏。
2. 批量确认清单固定，列表／revision变化时阻止陈旧提交；确认前无写入，重复点击仅一次提交。
3. 全成功、部分失败、全部失败、批内ServiceUnavailable／幂等处理中，以及整请求超时／5xx。
4. 未知结果读取失败、修订未变、修订变化、当前账号权限变化；不得将其他人更新算成本次成功。
5. field_only、paired、旧accuracy及缺字段历史响应；规则移除、活动案例保护、治理与准确性分离。
6. 发布目标／digest／阶段变化后旧确认关闭；后端仍完整执行来源、版本及补偿门禁。

## 7. 风险、回退与下一阶段

R1／R3／R9及前阶段未验证风险不变。分组不替代独立质量核验，公开清单尚无逐条质量信号，仍需详情核对。
未知结果长期不变时保持阻止重发，需按原审计／运维恢复路径排查，不能由前端猜测回滚。
正式准确性、实际调用节省、可靠回退版本及生产能力均未验收。
docs目录现有忽略规则保持，磁盘文档不等于远程Git持久化；未更新部署指纹，启动门禁不绕过。

回退：仅撤销本阶段6个前端文件的对应差异与文档记录，移除PublicationSummary及其引用；
MemoryAdmissions保留前阶段已有性能diff，不可整文件checkout。无后端、数据库或历史事实回退。

下一阶段Phase 5须先核实已有收益评估、可追溯基线和独立参考，缺少证据则只显示unknown，不默认调用模型或补跑提取。
本阶段完成授权范围后停止，等待明确继续；不自动处理前阶段暂缓的判定规则或运行验证。
