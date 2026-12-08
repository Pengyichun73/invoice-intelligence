# C2：完整字段绑定与 Rerank 回归交付

日期：2026-12-08。承接[剩余工作计划C2](remaining-work-plan-2026-12-08.md)与[C1报告](c1-recovery-report-2026-12-08.md)。
HEAD：`2aea2d2e4bec1cd866517fecf48929aa7e8396ed`，保留既有工作区差异；未创建分支、提交、推送或部署。
本批仅C2代码修正与隔离工程验证，不进入C3，不操作实时容器、模型、原件、数据库或云资源。

## 1. 结论与实际发现

完整bind回归已发现并修正两处防御性／正确性遗漏，而非新增评分策略：

1. 获取活动或固定字段索引后没有再次校验记录自身的tenant_id。注入“Repository返回外租户索引”的合成反例时，原实现继续调用Provider。
   现于读取目录及远程Provider前返回明确冲突。该反例不证明真实SQL仓库曾泄漏跨租户数据。
2. 模型建议分支以空exact_by_path重新评分，丢失当前标签实际命中的批准别名ID，从而可能遗漏这些别名的必需上下文。
   现重新识别同名批准别名，仅保留其上下文门禁及来源引用；不继承精确命中的分数，不增加重复别名累计加分。
   不满足必需上下文且没有独立当前关联支持的合成错误放行，现转为待审。

已有权重、阈值、当前关联可以提供的合法支持、负向规则、候选竞争和正常完整匹配均保持。
缺失必需上下文而被错误放行的分支会改变决定，这是修复目的；不宣称所有输入的前后结果完全等价。
没有调整InvoiceExtraction、Schema、Workflow、API、租户来源、Actor或权限；没有增加缓存平台或跨请求Rerank缓存。

## 2. 修改文件、入口与依赖

| 文件 | 实际调整 | 影响 |
| --- | --- | --- |
| application/services/field_semantic_binding.py::bind | 对active／pinned索引记录再次校验可信租户 | 错租户来源在Provider前阻断 |
| 同文件::_score_candidates | 模型重新评分保留同名批准别名ID的上下文门禁，exact_score仍按原规则 | 防止模型建议跳过已有硬约束 |
| tests/test_binding_full_chain.py | 新增49个完整入口用例 | Schema 5、真实目录组装／过滤校验／评分／最终决定，外部Port为Stub |
| tests/test_isolated_extraction_binding.py | 为原SimpleNamespace索引夹具补齐tenant_id | 对齐既有FieldSemanticIndexVersionRecord契约，保留原2个评分断言 |
| scripts/run-acceptance.py | CORE包含新完整入口测试 | 有限单轮执行，不引入服务操作 |
| scripts/acceptance-style-scope.json | 纳入两个实际修改的测试文件 | 保持F及E/I门禁，不新增ignore |

依赖仍为原Application Service → Catalog／Projection Repository／Index／Provider Port → 原Adapter。
Rerank快照仍仅在同一次bind的局部变量；不复用绑定决定，当前候选、上下文、类型、负向规则和分差仍真实计算。

## 3. 新增完整入口覆盖

| 分支 | 用例数 | 断言重点 |
| --- | --- | --- |
| 两租户并发正常绑定 | 1 | 同标签绑定到各自字段，目录／索引／别名引用不串租户，每次完整同输入Rerank只调用一次 |
| 外租户active索引 | 1 | 明确冲突，Embedding及建议零调用 |
| 同标签、不同租户上下文 | 2 | 自身批准上下文有效；不能借用另一租户锚点；不移除独立当前关联的原支持规则 |
| 下一次bind的输入／版本变化 | 7 | same、目录、索引、策略版本、Provider、定义、候选顺序均重新执行；不跨调用缓存结果 |
| 检索返回作用域损坏 | 5 | 租户、Schema、目录、索引、未知字段被原过滤验证拒绝；不进入Rerank／模型 |
| 空／部分合法重排 | 2 | 不作为完整快照复用，缺失候选分数不补造；部分结果仍按原规则，不一律当失败 |
| 非法重排：首次与建议后两阶段 | 8 | 未知ID、重复ID、NaN、Infinity安全降级；下一bind能恢复，不缓存失败 |
| 高分下的硬门禁 | 7 | 负向别名、负向上下文、缺上下文、类型、位置、模型竞争、别名竞争仍阻断 |
| 四个Provider边界取消 | 4 | dense／sparse／Rerank／建议的CancelledError传播，后续阶段不运行；新请求无半成品复用 |
| 两租户交错取消 | 1 | 取消A不取消或污染B；后续A可独立完成 |
| 固定索引作用域与版本 | 5 | 外租户、错目录、错Schema、未就绪、缺失均拒绝；不回退到另一个活动版本 |
| 有限重试与预算 | 2 | 实际QwenRemoteClient重试控制器＋Mock transport；一次瞬态成功／耗尽，显式共享预算不重置，租户计数独立 |

新49项与原10项Rerank定向用例均保留；加请求预算与字段关联等既有回归，共206项定向通过。
真实服务构造器与当前18字段Schema生成目录，不通过Mock评分／最终决定来证明自身。
所用合成值符合原受控建议的安全输入白名单；没有为让数字编号进入模型建议而放宽输入规则。

## 4. 首次失败与修复证据

- 租户反例RED：artifacts/c2-binding-20261208/tenant-boundary-red.log；修正前未抛冲突，Provider仍可继续。
- 上下文反例RED：artifacts/c2-binding-20261208/context-boundary-red.log；缺本租户必需上下文仍accepted。
- 关联GREEN：artifacts/c2-binding-20261208/targeted-final.log，206项通过。
- 新夹具先后纠正了suggest的options契约、安全值白名单、缺框时current_value_unique、完整family候选顺序及观察记录。
  这些是测试准备错误，未通过改生产Schema／安全白名单／权重来取得通过。
- 旧固定索引测试替身缺tenant_id，在新校验下暴露；只补齐真实Port已有属性，不使用getattr默认当前租户绕过校验。

## 5. 完整工程与独立复核

最终稳定工程轮次：`artifacts/continuous-acceptance/20261208-121516-849500/report.json`。

| 检查 | 实际结果 |
| --- | --- |
| 后端全量pytest | 3130通过，0失败／错误／跳过，7条既有依赖警告 |
| 新完整bind用例 | XML确认49项，计入全量3130项 |
| 前端单测 | 266通过，0失败／跳过 |
| 生产／隔离构建 | 均通过 |
| Ruff／F／本轮E-I | 均通过，全库0问题 |
| 工作台／控制台 | 各224场景通过，无溢出或页面异常 |
| 治理／交互／最新功能 | 16治理场景、共享交互及9组最新功能链通过 |
| 版本绑定 | source_changed=false；前后指纹42c124aa9fe6b19738c11a76088fc384649f40785df11c061a2668a1ad40896d |
| 工程状态 | passed／regression_passed／lint_clean=true |
| 全局／业务／部署 | global_acceptance_passed=false、business_acceptance_passed=false，未部署 |

一次独立只读最终复核未发现阻断问题，没有修改源码、运行验证或读取私有凭据；实际执行证据来自上方轮次。
复核特别指出：预算由测试包装层显式注入，仅证明控制器与本次复用的组合行为，不能据此宣称生产Adapter、持久化Repository或重启恢复预算已验收。

## 6. 能证明与不能证明

- 可证明本批合成条件下的完整Application绑定、目录组合、返回作用域校验、当前硬门禁、局部复用、取消传播及有限请求预算行为。
- Alias Repository和Index Store的外部I/O为可计数替身；并未执行实际SQL谓词或Milvus Collection过滤。真实存储、租约／Worker及恢复贯通仍留C5。
- 重试测试执行既有Qwen控制器，但底层发送闭包为Mock；没有真实Qwen／Embedding／Reranker／OCR调用、模型费用或图片提取。
- 取消意味着本地协程停止后续工作，不意味着远程已发送请求一定停止或退费，也不退回已消耗的预算。
- 不据测试调用次数宣称真实延迟／成本改善，不据合成标签宣布业务准确率或记忆收益通过。
- 没有新增跨请求缓存、精确命中远程短路、预算上限调整、A／B／C执行器或连接池／Worker调优。
- global_acceptance及business_acceptance仍需独立证据；本批不部署，因此当前运行镜像可能未包含修正。

## 7. 回退及下一步

只撤销本批tenant防御校验及模型别名上下文修正、新完整入口测试及其执行器接线；
同一文件中此前Phase 3局部复用、R9及其他已有工作区修改保持，不整文件checkout。
撤回门禁修正会重新引入对应合成反例风险，须同步恢复阻断记录；无数据库变更，不需也不执行数据恢复。

本批结束后停止，下一可选为C3的A／B／C执行器与独立参考资格工具；不自动读取真实资料或启动收费实验。

**C2授权代码修正与隔离工程验收完成。** 新用例、首败、修正及稳定回归均已记录，当前PG／Milvus／Provider与运行镜像仍待独立验收。
