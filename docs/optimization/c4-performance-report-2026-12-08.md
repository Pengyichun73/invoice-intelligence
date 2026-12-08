# C4：性能证据与小范围优化

日期：2026-12-08。计划：[剩余工作C4](remaining-work-plan-2026-12-08.md)。前一稳定版本：[C3交付](c3-knowledge-abc-report-2026-12-08.md)。

## 范围与决策记录

- 本批G1：现有准入列表的合成临时SQLite SQL计数、等价批量治理读取、定向与稳定完整工程回归已通过。
- G2未授权：不启动本机／公网服务，不连接真实数据库，不读取真实账号／票据，不进行真实网络或SQL执行计划测量。
- 不调连接池、Worker、模型并发及重试，不加索引／表／迁移，不新增缓存／依赖／公开API，不提交推送或部署。
- Ruling：沿用当前工作区及报告作为账本，不另建worktree或按skill自动提交；保留所有既有改动。只实施C4，结束即停止。
- Ruling：计划将入口写作memory_admission.py，实际列表位于memory_governance.py；以真实Router→Service→Repository为准。
- 接口：准入Repository先返回可信租户的有序分页；案例Repository按本页IDs读取全部治理状态；Service恢复原顺序，缺失仍404。检索get_many的审核／有效／版本过滤不复用。
- 来源筛选仍按原20条扫描、60条上限及4路来源核验；只合并案例装载，不声称消除来源核验自身SQL。

## 执行证据

HEAD：2aea2d2e4bec1cd866517fecf48929aa7e8396ed，保留此前C1／C2／C3／R9及其他工作区差异。
前一轮C3的3165后端／266前端仅是基线，不代替本次修改的最终结果。

### 实际查询计数

使用临时文件SQLite与SQLAlchemy before_cursor_execute计数，不记录参数和业务值。
实际调用MemoryGovernanceService、SQLAlchemyMemoryAdmissionRepository和SQLAlchemyExampleRepository，
比较原逐项装载与新列表的完整Domain结果；真实Provider请求0、真实业务读写0。合成夹具仅创建读取所需四表，不验证外键事务。

| 场景 | 修改前SQL数 | 修改后SQL数 | 边界 |
| --- | --- | --- | --- |
| 无游标1条 | 2 | 2 | 准入页＋案例装载 |
| 无游标10条 | 11 | 2 | 同租户、同状态／字段过滤 |
| 无游标50条 | 51 | 2 | 完整结果与原逐项读取相同 |
| 无游标100条 | 101 | 2 | 只装当前页，lookahead不装载 |
| 带游标100条 | 102 | 3 | 原有游标事实核对另需1条 |
| 空页 | 未单独测前值 | 1 | 无案例装载 |
| 来源筛选每扫描20条 | 21 | 2 | 来源核验为Stub；不包含其内部SQL |
| 内部批量205个唯一ID | 原方法不存在 | 3 | 每块100；功能边界验证，不是压测 |

这只证明读取次数及返回等价，不证明PG查询计划或公网耗时。来源核验仍按记录执行，有自己的读取；
不得将2条SQL称为整个真实来源筛选路径总量，也不把本机临时库耗时外推为生产p50／p95。

## 实现、入口与依赖

| 文件 | 本批修改 |
| --- | --- |
| application/ports/examples.py | 新增内部get_many_for_governance契约 |
| infrastructure/persistence/sqlalchemy_examples.py | 可信租户＋ID集合查询，去重保序、100个唯一ID分块、复用原领域转换 |
| application/services/memory_governance.py | 普通页及来源扫描页批量装载，原顺序组装，缺失同为404 |
| tests/test_governance_page_reads.py | 18项合成测试，含SQL、等价、全状态、无效、缺失／跨租户、分页、失效刷新及错误 |
| tests/test_admission_source_status_filter.py | 测试替身实现新增Port；保留原稀疏扫描／跨页／状态／权限断言 |
| scripts/run-acceptance.py、acceptance-style-scope.json | CORE及lint接线 |

调用方向仍为GET /api/v1/memory/admissions → MemoryGovernanceService.list_admissions →
原准入Repository分页 → 案例Repository.get_many_for_governance → 当前页组装。
Router、请求体／响应、权限和可信租户上下文不变；没有修改InvoiceExtraction、Workflow或bootstrap。
新Port继承到现有IndexProjectionRepository，仍由同一SQLAlchemyExampleRepository实现，不新增Provider或第二套Repository。

治理读取不过滤is_valid或准入状态；pending／rejected／quarantined／suspended／invalidated仍可展示。
检索get_many的严格Scope、is_reviewed／is_valid过滤及后续独立准入批准门禁保持原样，不为治理页放宽检索。
返回按输入唯一ID顺序，缺失及外租户省略；Service发现当前页案例缺失仍404，不返回部分页或泄露外租户存在性。
空输入不建Session；分块失败不返回已成功部分，不缓存；大小写和首尾空格不静默归一化，沿用单条精确查找语义。
批量读取不代表批量审批事务，逐条revision／幂等／审计规则保持；不从列表快照授权写入。

## 首次失败与修复

- initial-red.log：首版合成夹具的无效案例遗漏既有必需原因／时间，先修夹具，不改Domain规则。
- sql-red.log：确认普通页11／51／101及带游标102次；缺少新Port导致预期失败。来源分支使用StaticPool单连接时并发读取出现SQLite驱动错误。
- sql-baseline-red.log：改用临时文件库独立连接后，来源分支稳定显示21条，普通页仍N+1，排除夹具驱动问题。
- first-green.log：两条新增标识断言误要求比旧方法更严格的空白规范；读取原_require_text后改为验证原精确匹配语义，不新增规范化业务规则。
- directed-green.log：18项新增＋4项原来源筛选＋8项准入批量读取＋1项Run过滤，共31项通过；Ruff涉及文件检查通过。
- executing-plans要求的一次独立只读审查未发现阻断或重要缺陷；审查者没有运行测试，明确来源核验内部SQL及真实性能未验收。

### 最终稳定工程

artifacts/continuous-acceptance/20261208-125705-990560/report.json：后端3183项，失败／错误／跳过均0；
前端266项通过，失败／跳过均0；正常及隔离构建、全库lint／F类／涉及文件样式均通过。
工作台224／控制台224／治理16场景、共享交互及优化浏览器检查通过，均为合成数据／拦截环境，不是实际业务写入。
source_before／source_after均为719dcbd73812eb4648319e66ab2ede2392a0ff4033fda894b4d0dccac72ae5d7，source_changed=false。
passed／regression_passed／lint_clean=true；global_acceptance_passed／business_acceptance_passed=false。
定向、首次失败、SQL范围摘要及最终报告引用保存于artifacts/c4-performance-20261208。

## 性能分层、未完成与条件任务

| 层次／计划项 | 当前事实 | 状态 |
| --- | --- | --- |
| 准入记录／案例SQL次数 | 上表合成真实Repository计数及等价用例 | G1通过 |
| 浏览器认证／响应头／正文User Timing | 复用既有requestTiming.js最近40请求及脱敏measure，不改上报或缓存 | 已有能力；本轮未实测 |
| 本机／公网冷暖、渲染及网络 | 无G2，本轮请求0 | 待授权与服务就绪 |
| PG数量／耗时、EXPLAIN及池等待 | 临时SQLite不是PG；未连接实际数据库 | 待G2，不加索引 |
| 来源核验内部逐项读取 | 保留原来源语义与4路并发，没有计入Stub以外的真实SQL | 未优化，待实际证据 |
| 连接池／Worker／模型并发 | 无饱和或等待证据 | 条件不满足，不调参数 |
| 收费模型、业务收益、全局贯通及发布 | 未执行 | global／business仍false，未部署 |

后续G2测量沿用[Phase 6观测指引](phase-6-observation-guide.md)：固定源码／身份／入口／数据范围，
明确本机与公网各代表读取3～5次的请求上限及窗口；只读既有资源，不刷新提取／治理任务，不启动未知队列消费者。
分别记录认证、响应头、正文、渲染、SQL与连接等待。中位数／范围仅描述这些样本，不声称SLO。

## 回退、后续与停止

回退只撤销新增批量Port／Repository方法及list_admissions接线，恢复本批之前逐项装载，保留已有分页／来源核验／权限。
按本批diff移除新增测试与验收接线，不整文件回退既有C1～C3／R9改动。无数据迁移或配置变更，不恢复覆盖数据库。
失败证据与报告保留。docs／tests仍受现有ignore约束，本地文件存在不代表Git远程已持久化。

本批G1已完成并停止；真实测量待G2。C5还需明确共享中间件命名空间及恢复目标的G2／G3授权，不自动开始。
