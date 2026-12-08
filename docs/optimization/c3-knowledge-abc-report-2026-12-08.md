# C3：A／B／C离线工具与参考资格核验

后续已补充既有Gold／审核事实的只读采集及ABCManifest接入，见[离线补缺交付](offline-reference-and-hybrid-design-2026-12-08.md)。
本报告保留初始工具交付状态；真实资料读取／独立性与发布权威、实际A／B／C生成和正式评分仍未完成。

日期：2026-12-08。依据[剩余工作计划C3](remaining-work-plan-2026-12-08.md)、[Phase 5设计](phase-5-evaluation-design.md)及[C2报告](c2-binding-report-2026-12-08.md)。
HEAD：`2aea2d2e4bec1cd866517fecf48929aa7e8396ed`。保留既有差异，不提交、推送或部署；本批不进入C4或C7。

## 1. 交付范围与原计划差异

本批实现C3的**G1离线工具与隔离验证**，没有读取真实参考库存或判断导出。
G2真实材料盘点、服务端参考／发布权威核验、实际L2／L3运行适配器及正式收益评分仍未执行／实现。
不能把本批合成测试样本数当作真实可评分发票数，不能宣称已经跑过真实A／B／C实验。

现有MemoryBenefitEvaluationService.run_case在变体运行前要求活动字段目录、合格案例索引和完整Gold；
measure_memory_benefit.py与summarize_paired_judgments也固定vision／vision_ocr／vision_ocr_memory及其原门禁。
这些变体不隔离“Schema基础语义／字段知识／案例知识”，直接改名或重用其阈值会产生错误结论。
因此保留原入口，新增无网络能力的本地工具，先支持已保存A／B／C判断的L1重汇总与恢复；
L2／L3只输出待授权计划。没有为实现名义上的三次生成而切换活动目录、放宽Gold或新建另一套业务流程。

若后续需要真实生成对照，必须先针对现有链路设计并隔离验证可信的运行适配器，证明三个因素实际受控，
再满足G5样本／发送预算／费用门禁。当前CLI没有live或动态Provider加载入口。

## 2. 新增与修改

| 文件 | 职责 |
| --- | --- |
| scripts/knowledge_abc.py | 私有技术清单校验、固定A／B／C绑定、参考来源资格与泄漏台账、保存判断核对及诊断计数、本地检查点 |
| scripts/evaluate_knowledge_abc.py | preflight／summarize／replay／plan四个离线命令，安全错误与防止覆盖输入 |
| tests/test_knowledge_abc.py | 35项合成隔离用例，含CLI子进程、检查点并发／取消／损坏与输入保护 |
| scripts/run-acceptance.py、acceptance-style-scope.json | CORE及实际修改文件的lint接线 |
| README、架构、实施进度与本报告 | 实现／声明／真实权威／正式评分分层 |

依赖方向：本机运维脚本 → 固定18字段Schema及既有有限计数器。没有改业务Application Service、
Repository、API、InvoiceExtraction、Workflow、权限或数据库；Pydantic模型仅描述本地技术工件，不是新业务Entity。
不新增依赖包、服务、数据库、监控平台、前端页面或常驻任务。

## 3. 因素与来源契约

三种绑定共享同一租户、实验、Schema、模型、基础Prompt、预处理、辅助证据、验证／比较策略、视觉基线与代码指纹。

| 模式 | 字段知识 | 案例知识 |
| --- | --- | --- |
| A | 空，只记录Schema基础语义 | 空 |
| B | 固定field_only发布引用 | 空 |
| C | 与B完全相同的字段版本／checksum | 另有固定paired引用及案例版本／checksum |

清单及各模式有不可变摘要；B/C字段绑定不一致直接拒绝。保存判断必须同时匹配模式、原件checksum、
模式绑定摘要与参考摘要；不接收vision等旧变体为A／B／C的替代，不缺一补跑，不把失败／未知伪装完成。

每条参考保留来源ID、来源对象checksum、原Schema、确认人／时间及字段级状态／规范化值摘要，
不包含完整发票值。frozen_gold、review_corrected、confirmed_correct、local_confirmed具有候选资格；
ai_reference与confirmed_incorrect不提供替代正确值，即使附带人工身份文字也不改变来源类别。
人工来源实质冲突、争议、不可读、缺少确认或比较策略不匹配的字段排除，部分参考只覆盖其明确字段。
旧Schema必须有显式转换引用、checksum和目标Schema；原来源、原确认人及原Schema保留，不执行自动转换或回写Gold。

这些均是**本地导出材料的声明及一致性核验**，不是对数据库审批事实或对象签名的在线验证。
所以reference_authority_verified=false、execution_metadata_authority_verified=false、official_scored_fields=0、
business_acceptance_passed=false；即使离线报告一致，也不能用作治理发布／激活凭证。

## 4. 泄漏核验与诊断指标

- 同checksum或同origin_group表示已知同图／重扫重叠，只归历史诊断，不宣称独立泛化。
- 模板、供应商或原件归属未知时保持unknown；分组完整也只称declared，不证明做过视觉近重复检测。
- 训练来源同原件／重扫／模板重叠、知识或参考晚于冻结时点、发布晚于冻结时点、参考原件checksum变化会阻断回放。
- 输入重复原件、重复来源、未知字段、重复JSON键、额外私有正文、错误B/C组合等拒绝，不悄悄选第一条。
- 报告提供来源库存、字段覆盖／排除原因、同图／模板／供应商声明及无法比较的原因，不输出原件值、确认人或私有路径。

有效A／B／C保存判断才计入可比较范围。诊断计数分别列A→B和B→C的可比较字段数、错→对、对→错及新增错误自动通过，
未知判断和无参考字段不进入分母；不使用18×票数冒充参考覆盖，也不使用净差替代有益／有害变化。
这些是已保存判断在给定材料下的诊断统计，不是已证明的因果收益、准确率提升或正式收益评分；本批没有引入新的通过阈值。

## 5. 断点、取消、预算与安全

- 检查点同时绑定完整清单摘要和保存判断集合摘要；每条完成记录还与输入判断的内容摘要核对。
  修改代码、参考、绑定、预算或保存判断都不能复用旧成功；篡改检查点字段同样拒绝。
- 单写者锁在读取检查点前取得，取得后重读；不能用等待锁之前的旧快照覆盖。锁丢失或进程异常遗留不自动接管。
- 写前标pending，完成后原子替换并fsync。已完成模式可复用；模式间取消可从下一项继续；在途取消或未知pending拒绝自动重放。
- 文件不存在才是首次初始化；已有null、缺键或其他损坏不能当成新任务。只清理本次自己的临时文件／锁，不删除业务数据。
- 复用既有QwenRequestBudget的有限计数能力，但这里限制的是逻辑模式读取次数。logical_mode_starts与new_mode_starts分别报告累计和本次开始数，
  不伪称已控制实际Provider发送；外部请求数始终0，因为当前Adapter只读已有判断。
- L2／L3计划列出用户声明的各Provider发送上限，调用估算不足时为null，不编造费用。L2保持视觉／辅助快照固定，视觉和OCR新增上限为0。
  live_adapter_implemented、can_execute均false，实际费用上限与重试策略仍待绑定及授权。
- JSON输入限制16MiB，案例上限1000用于资源保护，不是性能承诺；本工具面向小批次，未执行批量压测。
- CLI不覆盖现有报告、清单、判断或检查点输入；错误只输出固定安全码，不输出Pydantic input、原异常或文件正文。

## 6. 手动入口

以下命令供G2授权且已有合法导出后使用；本批没有针对这些真实路径执行。
不要求用户重新标注53张或手写全部字段：后续由执行者先核对现有可信导出的实际结构，再适配生成私有清单；当前未连接实时导出器。
manifest为knowledge-abc-v1 JSON；rows是当前模式的无值判断JSON数组，不能直接换入旧三变体JSONL。
本地技术工件用匿名引用，不放供应商名称、发票值、凭据或原件路径；完整工件结构与合成示例可参阅新增测试的manifest_data／saved_rows。

```powershell
# 只核对声明与覆盖，不创建提取Run或模型请求
./.venv/Scripts/python.exe scripts/evaluate_knowledge_abc.py preflight .data/knowledge-abc/manifest.json

# 重汇总已存在的三模式判断；缺失／不兼容时非零退出，不自动补运行
./.venv/Scripts/python.exe scripts/evaluate_knowledge_abc.py summarize .data/knowledge-abc/manifest.json --rows .data/knowledge-abc/saved-judgments.json

# 本地可恢复读取；未知检查点拒绝重放，不操作服务端Checkpointer
./.venv/Scripts/python.exe scripts/evaluate_knowledge_abc.py replay .data/knowledge-abc/manifest.json --rows .data/knowledge-abc/saved-judgments.json --checkpoint .data/knowledge-abc/replay-checkpoint.json

# 只输出L3待授权计划，没有运行推理的选项
./.venv/Scripts/python.exe scripts/evaluate_knowledge_abc.py plan .data/knowledge-abc/manifest.json --level L3
```

退出码0只代表本地命令在其限定范围完成，不表示正式评分或业务验收通过；不可比较／资格阻断为1，损坏／不兼容工件为2，中断为130。
写入--output时要求新文件，历史报告保留。遇到pending或遗留锁先排查原过程和已保存事实，不换新编号反复执行取得通过。

## 7. 验证与首次失败

35项新增用例及既有收益、预算入口／汇总、队列与执行器关联共83项通过；Ruff通过。
覆盖因素元数据、AI／否定／争议来源、部分参考、旧版显式转换、训练／时间／同图重叠、缺失／重复／错误版本判断、
单写者、完整／部分恢复、在途取消、预算耗尽／0预算、源判断变化、检查点篡改、CLI错误脱敏与输入覆盖。

初始失败包括缺少工具模块；实现中有限计数器方法名先与已有consume契约不一致，已按原接口修正，没有修改计数器。
检查点源判断摘要、缺失pending键的RED记录保留在checkpoint-red.log与checkpoint-shape-red.log。
独立只读审查发现已有JSON null误当首次执行，已补RED→GREEN；不读取判断、不改原null文件。
证据目录：artifacts/c3-knowledge-abc-20261208。复核者没有运行测试；修复后只读复核确认该项闭合，无新增发现。

完整工程轮次：artifacts/continuous-acceptance/20261208-124305-950004/report.json。
后端3165项通过，失败／错误／跳过均0；前端266项通过，失败／跳过均0。
正常及隔离构建、全库lint／F类／涉及文件样式、工作台／控制台／共享交互／治理／优化浏览器检查均通过。
source_before与source_after均为c8782a90b12f5d791b874cf365933e5d9cd14f0ebd71b4609bad74c3ee8448a2，source_changed=false。
passed、regression_passed及lint_clean为true；global_acceptance_passed、business_acceptance_passed为false。
浏览器使用已有合成数据及请求拦截设施，不是实际中间件、真实参考或公网验收。C2旧报告仅保留为历史。

## 8. 未完成、回退及下一步

| 项目 | 当前状态 |
| --- | --- |
| C3离线清单／L1工具代码与合成验证 | 已实施；35项新增、83项关联及稳定完整工程通过 |
| 真实资料盘点与自动导出适配 | 未执行／接线；需要G2，当前真实扫描数0，不编造真实样本覆盖 |
| 来源／发布权威及完整成员核验 | 未连接真实Repository／对象，不能凭清单自称通过 |
| 实际L2／L3三模式运行适配器 | 未实现；旧链路不直接改名，后续先设计及隔离验证再获G5执行 |
| 正式准确率、收益、成本和生产验收 | 未执行，business／global不因本工具通过变true |

本批没有真实原件上传／提取、模型／OCR／Embedding／Reranker调用、容器／服务／数据库／云操作、迁移、提交推送或部署。
回退仅移除新增两脚本、测试与执行器接线及本批文档；保留此前C1／C2／R9和其他工作区改动。
没有业务数据变更，不恢复覆盖数据库或Gold；私有报告、失败证据与检查点不自动删除。

本批结束停止。下一可选C4；C3真实资料对齐可在G2授权后补充，C7仍以前述权威、独立参考及运行适配器为进入条件。
