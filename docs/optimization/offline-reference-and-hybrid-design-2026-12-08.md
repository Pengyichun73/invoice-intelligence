# 不启动服务的参考与混合拓扑代码补缺

日期：2026-12-08。用户明确要求“先实现不开启服务的代码设计”。
本批承接C3／C5未完成项，属于明确的离线代码补缺，不是新增C8，也不绕过C5／C6的真实运行和发布门禁。
保留HEAD 2aea2d2e4bec1cd866517fecf48929aa7e8396ed及所有既有差异；不提交推送或部署。

## 1. 范围与授权

- 允许：读取源码／既有报告，新增纯适配与注入接线，内存替身／临时文件测试、必要工程回归及lint。
- 不执行：项目服务／容器启停、真实数据库／云连接、真实原件／真值读取、模型／OCR／Embedding／Rerank调用、迁移或部署。
- 新增模块不在import时读取凭据、创建连接或执行进程；不安装依赖、不复制数据库或构建另一套基础设施。
- 执行前未发现属于本项目验收命令的遗留Python进程；不终止其他项目进程。
- 沿用executing-plans和TDD：初始缺模块失败、定向修正、一次独立只读审查、稳定工程回归后停止。

## 2. C3只读参考适配

新增scripts/knowledge_abc_references.py，调用方向为本机运维调用者 → 既有Application读取Port → 原事实／对象。
ReferenceFactAdapter接收DocumentReferenceRepository、GoldAnnotationRepository、GoldObjectStore、ReviewedExampleRepository；
没有新业务Repository、API、MCP客户端或bootstrap内重复组装。

### Frozen Gold

1. TrustedTenantContext要求现有READ_EVALUATION，先于任何读取；document_id＋可信tenant查询并验证预期checksum和available状态。
2. 读取当前GoldCaseFact，只接受当前Schema 5.0.0、完整frozen状态、对象引用／checksum及实际裁决人／冻结时间。
3. 深拷贝事实快照，读取对象后再次核对16MiB上限、checksum、重复JSON键；复用FrozenInvoiceGold.from_row验证18字段、类型和原件证据。
4. 核对case_id、template_group、版本与事实，最后重读原件与Gold快照；任何漂移拒绝。
5. 返回既有ReferenceClaim：原件／源checksum、原Schema、实际确认时间、确认人稳定匿名引用、逐字段state与value_digest。没有复制原值到报告。

旧Schema显式拒绝并要求转换记录，不自动将19字段改成18字段，不修改／修订／冻结任何Gold。
确认人仅做匿名引用，不伪造新确认人或时间；原始身份及事实仍在原Repository中。

### 已审核案例

要求现有GOVERN；按可信tenant＋example_id读取，只接受当前Schema、已审核且有效事实。
confirmed_correct／corrected只提供该字段的部分参考；confirmed_incorrect不提供替代正确值。
reviewed_value为空或NULL时缺少独立presence语义，保留review_null_presence_unknown，不自动认定“原件缺失”。
采集前后核对原件与事实摘要；跨租户与不存在统一404。没有借用长期记忆approved条件篡改审核事实含义。
审核来源source_checksum为本次读取事实投影的规范摘要，不伪称原数据库提供了对象checksum；冻结Gold则沿用已保存对象checksum。

### 与C3原工具衔接

bind_reference_reads接收原ABCManifest，核对tenant／case checksum／快照已重读及比较策略，重新Pydantic校验后返回新清单。
原清单不变；相同来源重复接入幂等，变化的同源记录拒绝，不覆盖旧参考；不改冻结时间、知识绑定或分组。
fact_snapshot_rechecked仅说明这次读取的事实稳定；independence_verified保持false，原preflight的reference_authority_verified仍false。
事实采集不能证明模板／供应商独立、发布成员完整或排除所有训练泄漏，正式评分仍不得直接通过。

新技术比较键abc-typed-value-v1须由清单显式绑定；它不是生产评分阈值变更。
复用Schema类型、名称标点规则及已确认NULL语义；Decimal以数值等价键表达，日期用Schema结果，编号保留数字／标点／内部空白差异。
未使用宽泛相似度或hyphen提示生成一致结论，未更改InvoiceExtraction或生产比较策略。
旧判断的比较契约不能自动沿用；无效值只返回固定安全错误，不抛含input_value的原始Pydantic正文。

## 3. C5远端PG管理适配

新增scripts/branch_acceptance/postgres_transport.py：HybridPostgresAdapter、PgOperation及显式授权才可调用的run_pg_operation。

| 保护 | 实现 |
| --- | --- |
| 默认不执行 | execution_enabled=false且runner默认None；底层run_pg_operation另需allow_runtime=true，无自动启动入口 |
| 当前批次 | 固定12hex suffix，仅branch_acceptance／branch_checkpoint两库及其_restore、对应branch_test角色 |
| 固定远端 | 仅database-tunnel:5432业务／:5433检查点；不接受外部地址、URL query、任意端口或原库目标 |
| 身份库 | 不创建／覆盖原身份库；继续使用现有独立Realm导出恢复流程，本轮未验证该链路 |
| 客户端 | 既有postgres:16-alpine、pull never、restart no、固定项目网络、只读根、128MiB／32PID限制；不是新PG服务器 |
| 凭据 | 只挂私有pgpass文件，临时tmpfs中umask 077复制，兼容Windows挂载权限；不放密码到argv／摘要 |
| 创建 | SQL名称严格限定，密码有限字符；不用IF NOT EXISTS覆盖来源，不DROP补偿，未知结果不自动重试 |
| 归档 | 只写指定批次工件目录，新文件独占；PGDMP头、64MiB读取上限、流式checksum与源库／角色绑定 |
| 恢复 | 只接受本Adapter刚创建的_restore目标，无--clean，单事务且exit-on-error；尝试即消耗目标资格，成功／超时均不能自动重放 |
| 错误 | 不回显SQL、stdout／stderr或密码；返回固定错误码，超时保留unknown |

归档侧车checksum是本地一致性保护，不是签名或恶意篡改权威证明；私有工件仍须受控保管。
创建库后扩展失败可留下未完成测试资源，保留事实而不自动删除；恢复／超时重入需后续实际状态核对，不能换键重复写。
不向原业务库安装扩展或迁移；代码中的vector创建仅针对新批次业务库。

## 4. 现有工具接线与审查修复

- shared_controller.create_database新增可选adapter，显式注入时只按逻辑business／checkpoint分派，不再落回旧本机docker exec。
- shared_backup.backup_restore新增database_adapter，在任何输出目录创建、compose stop、SQL Engine或runner前核对批次、工件目录及执行开关。
- gateway.database_targets固定区分local／hybrid；hybrid需要合法批次前缀和database-tunnel主机，端口为5432／5433，禁止任意代理。
- 新测试manifest可显式database_transport=hybrid，旧manifest默认local，不重解释历史记录。
- 原共享CLI的实际混合环境预检仍拒绝，不因模块已编码就自动授权启动或声称完整运行组装完成。

独立只读审查发现P2：快照仍可能经旧Gateway查询本机PG，而dump／restore已用远端Adapter。
新增反例确认旧代码会到达compose stop；修复为在停服前统一验证：

1. Gateway明确hybrid＋固定database-tunnel目标；manifest必须显式hybrid。
2. 复用原validate_shared_config的进程／Provider／对象／索引／网络／批次全套约束。
3. 应用两DSN只能gateway:15432／15433且无query；所有进程同一绑定。
4. manifest宿主端口唯一有界，Gateway发布必须精确匹配127.0.0.1的api／stub／两库端口。

因此快照、dump和restore的事实源不能混用。错误配置测试断言compose、SQL Engine和runner均零调用。
这属于离线配置与行为契约验证，不证明当前SSH连接、PG客户端、Realm或恢复在真实环境已运行。

## 5. 文件与验证记录

新增生产运维源码两份：scripts/knowledge_abc_references.py、scripts/branch_acceptance/postgres_transport.py。
修改现有接线：shared_controller.py、shared_backup.py、gateway.py；业务src、Schema、Router和Workflow无变更。
新增测试：test_reference_fact_adapter.py、test_hybrid_postgres_transport.py；接入既有CORE及style scope。
格式化仅针对新增四文件，不批量整理历史代码；保留原有差异。

证据目录artifacts/offline-adapters-20261208：

- initial-red.log：缺新增模块，收集失败。
- first-green.log：初始20项通过；之后补接线、禁止重放及清单绑定等边界。
- gateway-red.log：缺固定混合网关映射，随后修复。
- nested-fact-red.log：嵌套Gold选择字典在对象读取期间改变未被发现；深拷贝后重读拒绝。
  此前mutable-fact-red.log中的直接修改冻结标量属于无效测试设置，已改为允许变化的嵌套字典反例，没有放宽事实或异常门禁。
- safe-digest-red.log：原Pydantic错误可带输入值；改为固定安全错误。
- review-gateway-red-2.log：启用远端Adapter＋旧本机Gateway可走到停服；补完整前置绑定拒绝。
- stable-directed.log：37项新增及关联共173项通过，涉及文件Ruff通过。
- 独立只读审查及修复复核确认网关错配P2闭合，无新增重要问题。审查者未运行测试；真实PG兼容性与运行组装未验收。

原CLI预检中的hybrid_adapter_required兼容错误码继续保留，表示实际混合运行适配尚未在CLI完成授权组装及真实校验，
不表示本批新增模块不存在；不能删除该保护来启动未验证链路。

### 最终稳定工程

报告：artifacts/continuous-acceptance/20261208-153628-437975/report.json。
后端3256项通过，失败／错误／跳过均0；前端266项通过，正常及隔离构建、全库lint／F类／涉及文件样式通过。
工作台224／控制台224／治理16及共享交互／优化浏览器检查通过，仍为合成／请求拦截环境。
新增测试实际15项参考适配＋22项混合PG保护，共37项；不计作真实票据或PG执行次数。
source_before／source_after均7ddbe4f0005914100ec83f66f892dc606b4f8e3e7858e430c0c9ccc6b7de87c5，source_changed=false。
passed／regression_passed／lint_clean=true；global_acceptance_passed／business_acceptance_passed=false。
最终证据摘要保存于artifacts/offline-adapters-20261208/verification-summary.json，真实服务运行及正式评分仍未执行。

## 6. 仍未执行与下一步

本批代码可在服务关闭时完成设计与替身验证，不要求用户手动启动来修正这些逻辑。
但以下仍需后续明确G2／G3及资源窗口，不能从本批推断通过：

- 真实参考导出／字段覆盖、原件和权威来源对齐；未知的本地旧版真值格式及其显式转换未臆造解析器。
- 发布／成员权威、重扫／模板／供应商分组和完整泄漏核验；正式准确性、收益及真实A／B／C生成仍未执行。
- 混合启动编排与保护基线的最终运行组装：动态ECS IP、可信SSH身份、库角色／扩展、Keycloak issuer与独立Realm、当前队列等。
- 真实pg_dump／restore、写入屏障、对象／索引／Checkpoint一致性、失败补偿和恢复验证。
- C6提交／推送／部署及有限访问复验；C6旧源码ZIP仅对应当时版本，不含本批源码。

本批不调整池／Worker／模型并发或资源配额，不启动OCR，不追加／恢复任何真实图片任务。
回退只撤销新增两模块、上述可选接线／测试接入及本批文档；不要整文件回退C1～C7差异。
无业务数据或运行配置变更，不需要恢复覆盖数据库／Gold。保留失败报告，不改变ignore或强制暂存。
本批完成授权的离线代码范围后停止，后续实际运行另按原门禁，不自动部署。
