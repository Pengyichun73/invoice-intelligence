# C5：混合拓扑预检与贯通前置保护

后续已按“不启动服务”的新授权补充参考采集、远端PG管理与备份接线代码，最新见[离线补缺交付](offline-reference-and-hybrid-design-2026-12-08.md)。
以下“Adapter未实现”等表述保留为本报告预检阶段的历史事实；完整启动组装、真实贯通及联合恢复仍未完成。

日期：2026-12-08。依据[剩余工作C5](remaining-work-plan-2026-12-08.md)及[C4报告](c4-performance-report-2026-12-08.md)。
HEAD：2aea2d2e4bec1cd866517fecf48929aa7e8396ed；保留所有已有工作区差异。

**阶段结论：C5尚未完成。本批完成只读现状核对、旧贯通入口防误执行保护及其工程验证；没有真实中间件贯通、联合恢复或部署证据。**
混合拓扑实际数据库／备份适配器仍未实现，当前入口明确拒绝执行，不将其包装为可运行的新贯通工具。

## 1. 已核实的当前环境

| 项目 | 实际证据与结论 |
| --- | --- |
| 本机发票项目 | Docker只读检查：API、全部原Worker、身份、SSH、MinIO、Milvus、etcd及旧本机PG均停止；相关restart为no |
| 三库连接 | 现有API指向database-tunnel:5432业务库、:5433检查点；Keycloak指向:5434身份库，是远端混合拓扑 |
| 已绑定ECS | 通过当前托管连接按项目实例与地域查询，Running，无启动／重启实例；实时公网IP与停止的原隧道配置不同 |
| 服务器归属 | 一次有界云助手只读docker ps：invoice-intelligence-storage项目只有postgres、postgres-checkpoint、postgres-auth，全部exited |
| 内存观察 | Docker共7940MiB；一次运行容器工作集求和5444MiB，差额约2497MiB。仅粗略快照，不是已预留内存、峰值或已证实OOM |
| 发票依赖配置上限 | 停止的Milvus4096MiB、Keycloak1024、etcd1024、MinIO512，合计6656MiB；上限不等于必需实际占用，但当前缺少安全并行运行余量证据 |
| 原业务保护基线 | 真实Run／队列／活动发布／DB内容本轮未读取，不能给出当前数量或声称内容前后逐字一致；不启动未知队列消费者 |

未操作其他项目进程／容器、共享ECS状态或Docker配额；未重建一整套基础设施。
云助手仅登记并执行只读盘点命令，不创建云资源或改配置。实时IP只用于本轮核对，没有将旧缓存当作当前连接，也未修改运行连接文件。
后续启动必须再次实时查询并复用可信HostKeyAlias，不能直接采用本报告或旧Compose内的地址。

## 2. 旧工具差异与本批实现

旧shared_controller.create_database及shared_backup直接docker exec本机invoice-intelligence-postgres-1／postgres-checkpoint-1，
gateway同样固定连接这些本机名称；原baseline依赖正在运行的真实API。它们不能代表当前远端三库。
不能为了让脚本运行而启动旧本机PG、重建真实API或绕过原队列核验；即使旧本机PG有数据，也不能据此验收当前拓扑。

| 文件 | 修改 |
| --- | --- |
| scripts/branch_acceptance/shared_controller.py | prepare／执行锁之前只读盘点，校验精确项目／服务归属、三库端点、就绪与manual-only；混合／未知目标拒绝 |
| scripts/run-shared-branches.py | 传播main退出码，拒绝不再显示为成功 |
| tests/test_shared_dependency_preflight.py | 36项合成保护用例，包含URL query覆盖及当前SQLAlchemy无连接参数转换 |
| scripts/run-acceptance.py、acceptance-style-scope.json | CORE及lint接线，不改变严格通过语义 |

调用方向：本机运维CLI → Docker只读inspect → 脱敏预检 → 满足旧本机拓扑条件才允许原执行器。
没有变更业务Router／Application Service／Repository、InvoiceExtraction、Workflow、权限、Schema、数据库或已有启停默认值。
没有添加云SDK、依赖包或常驻监听；托管认证只用于本机运维读取。

预检不输出Env、完整DSN、账号、密码、异常正文或未知主机内容；只保留固定服务名、已识别主机／端口、状态和安全原因码。
未知依赖、重复归属、未就绪、自动重启策略、非法／未识别端点均拒绝。未审定URL query全部拒绝，包括看似无害的选项，后续需要时应先审核而非静默放行。
can_prepare只表示旧执行器的配置前置条件成立，不代表网络、凭据、队列或完整验收通过；connectivity_verified始终false。
--folder同样先检查当前环境，不能通过历史目录绕过。预检不取得执行锁、不建库／Realm、不迁移、不停服。

## 3. 实际入口与证据

本轮实际执行：

```powershell
./.venv/Scripts/python.exe scripts/run-shared-branches.py --preflight-only
```

返回退出码2，topology=hybrid、can_prepare=false、connectivity_verified=false；
原因包括hybrid_adapter_required及API／SSH／身份／Milvus／etcd／MinIO未就绪。
这是**正确拒绝**的接入预检结果，不能记作贯通通过。原执行器不会在当前拓扑执行本机建库和备份。
实际结果保存在artifacts/c5-middleware-20261208/preflight-live.json。

首次失败及修复：

- preflight-red.log：12项初始反例失败，旧入口不存在预检且可进入prepare。
- preflight-first.log：URL解析抛SQLAlchemy ArgumentError，补固定安全错误处理，不输出原DSN。
- directed-green.log：样式清单重复添加已有脚本，严格执行器拒绝；只移除本批重复项，保留严格检查。
- directed-final.log：初版14项新增及关联85项通过。
- 独立只读审查发现P2：SQLAlchemy／psycopg的query可覆盖host／port／dbname等，authority分类不足。
- query-override-red.log：三库×七类query共21项反例失败；现装SQLAlchemy的无连接参数转换证明实际host可被query覆盖。
- 修复后review-green.log：36项新增及关联107项通过，涉及文件Ruff通过。只读复核确认P2闭合，无新增重要问题；复核者未运行测试。

初版完整轮次20261208-131407-847070虽各检查通过，但审查修复期间源码变化，passed／regression_passed=false，保留为历史，不作最终证据。
最终稳定轮次：artifacts/continuous-acceptance/20261208-131736-142496/report.json。
后端3219项，失败／错误／跳过均0；前端266项通过；正常及隔离构建、全库lint／F类／涉及文件样式通过。
工作台224／控制台224／治理16及共享交互／优化浏览器检查通过，均为合成／请求拦截环境。
source_before／source_after均ac826be8c7e1b7ac67f7e283d7b0d46f95a6310792bc167e4db2ad655a291a89，source_changed=false。
passed／regression_passed／lint_clean=true；global_acceptance_passed／business_acceptance_passed=false。
结束时docker ps确认发票项目无运行容器；本轮没有启停本机／服务器容器，不把该状态检查当成完整业务保护摘要。
历史失败和源码变化轮次保留，没有将C4历史通过当作本轮证据。

## 4. C5分支状态

| 计划范围 | 已编码／准备 | 当前验证层级 |
| --- | --- | --- |
| 环境归属、manual-only及旧拓扑拒绝 | 本轮补预检 | 实际Docker／ECS只读＋合成保护用例 |
| 当前远端三库创建／dump／restore与gateway适配 | 旧本机实现不能直接用；本轮未实现新Adapter | 未执行，不计通过 |
| C1实际PG竞争、Checkpoint旧租约与Worker接管 | 复用既有案例，尚未对当前混合拓扑接线 | 未执行 |
| 发布半组合／切换补偿、生命周期 | 复用既有隔离案例 | 未执行 |
| 手动启停、重复启动、失败清理与原状态恢复 | 现有脚本能力及G1测试仍保留 | 本轮未实际启停，不能据restart=no证明全链路 |
| 联合写入屏障、三方快照、独立恢复与索引重建 | 旧工具尚需混合拓扑适配 | 未执行 |
| 原Run／队列／活动引用／停止标志保护基线 | 必须在任何消费者和故障注入前读取 | 当前尚未形成完整基线 |
| 全局／业务／生产及部署 | 不因预检通过而通过 | false／未执行 |

## 5. 下一次可审阅的执行范围与门禁

计划G1“不包含真实业务或服务操作”，G2要求“明确手动启停的项目服务、读取账号、请求上限与时间窗口”，
G3要求“明确测试数据库、角色、Bucket、Collection、Realm及恢复目标”。本轮开始C5未提供这些实际运行窗口，
因此先完成可独立执行的只读预检与保护，不自动扩展为共享资源写入或停启。

后续需同时落实：

1. 先完成并隔离验证混合拓扑的操作／备份Adapter：通过现有SSH通道访问绑定实例的三库；建库／dump／restore不得转回旧本机PG；当前源码构建只供有限测试API／Worker，不部署原业务。
2. 为C5安排Docker资源窗口；保留其他项目运行边界，不擅自停止听书等容器、不扩容、不降低原依赖参数来取得通过。当前粗略内存差额不足以作为安全余量证明。
3. 明确远端仅invoice-intelligence-storage三PG、本机仅SSH、Keycloak、MinIO、Milvus、etcd的手动启停范围；不启动原业务API／Worker，不开放公网入口或OCR，不操作共享ECS停机。原先停止的依赖结束后恢复停止。
4. 使用既有运维身份取得只读业务基线，报告仅技术计数／摘要；历史队列未知、有待执行任务或保护标志异常即停止。业务数据不用于合成试验。
5. 固定单轮窗口（建议不超过45分钟，单步骤有界超时），身份仅新建测试Realm／账号及原有角色；业务API只对合成租户操作。原账号密码／角色不变。
6. 仅新建原工具命名规范下的新批次：branch_acceptance_<12hex>、branch_checkpoint_<12hex>、branch_test_<12hex>，四个branch-<12hex>-* Bucket、reuse_<12hex>_* Collection／Alias及独立Realm。必须先检查不存在，不覆盖同名资源。
7. 恢复只进入该批次数据库的_restore新目标、独立恢复Realm及本批对象／索引；先排空本批写入／固定事实再取快照。原业务库、Realm、Bucket、索引及引用不作为恢复目标。
8. Provider固定本地Stub并限制外联；真实模型／OCR／Embedding／Rerank／训练／财务调用0；结束先停本批任务、再恢复本次手动启动的依赖原状态，测试数据／卷与失败证据默认保留。

上述是待落实的边界，**不是已经接通或执行过的Adapter／恢复能力**。不进入C6，不提交推送或部署。

## 6. 回退与剩余风险

本批不改云配置／真实DB／容器状态或数据，没有数据回滚动作。
若撤销代码，只撤销本批预检及CLI退出码／测试接线，保留C1～C4及其他差异；但旧工具随后仍不适用于混合拓扑，不能将撤销预检视为可运行。
保留失败日志和报告；docs／tests的既有忽略状态不变，本地交付不代表远程持久化。
剩余重要缺口为实际混合Adapter、运行资源与G2／G3窗口、当前版本真实贯通及联合恢复证据，C5保持未完成。
