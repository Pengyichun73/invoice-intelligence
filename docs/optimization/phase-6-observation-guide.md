# Phase 6：等待来源与轻量观测

日期：2026-12-07。本文描述代码观测入口与后续取证方法，不是已执行的性能报告。
本轮未启动服务、浏览器、模型、容器或数据库，也未采集任何真实耗时。

## 1. 已有能力与等待分层

| 环节 | 可复用证据 | 能解释的范围与限制 |
| --- | --- | --- |
| 首屏 | 浏览器Navigation／Resource Timing及现有按需加载 | 文档、静态包、网络；不能单靠API耗时推算渲染或首次可交互 |
| 登录恢复 | 原OIDC流程、浏览器请求与有限认证日志 | 完整登录与token刷新；新增auth_wait只是某次API等待accessToken，不是整个邮箱验证码／Keycloak登录时间 |
| 页面切换 | 既有Vue异步组件、浏览器资源与API计时 | 懒加载、读取与显示要分别观察；本轮未新增路由渲染性能门禁 |
| 列表／详情 | 新增API User Timing、既有Trace和有界应用日志 | 身份等待、响应头／体与总耗时；列表响应慢不自动证明SQL慢 |
| 原件预览 | 原预览Blob／ObjectURL，Resource Timing | 请求与传输／解析；不把预览图片解码、PDF渲染算成后端SQL |
| 模型调用 | 现有模型效果页、model_call_recorder、操作Trace | 逻辑调用、实际尝试、Provider耗时及已知成本；不新增收费调用取证 |
| 审核／准入／发布 | API计时、服务器X-Trace-ID、原审计／持久化状态 | 响应与业务结果分开；超时不是事务回滚，不自动重复写入来测量 |
| PostgreSQL往返 | 现有数据库调用路径与后续获准的查询计划／等待信息 | 本轮只有源码形态，不能把HTTP等待直接叫数据库往返时间 |
| Worker | 原领取／lease／attempt／next_attempt与日志 | 队列等待、处理及投影分开；不运行任务或改变轮询来取得数据 |

API response_headers包含浏览器调度、连接、代理／Tunnel、传输与后端处理，不是纯网络耗时或纯后端耗时。
总API计时不包含write调用进入apiRequest前的指纹计算、上传前预处理、组件加载与DOM／图片渲染。
缺少某段计时表示该阶段未完成或未观测，不补成0。
成功读取和每个内部步骤未必写入JSONL；缺日志不表示请求未执行。排查时结合返回、既有队列／持久化事实，
不能仅根据单一日志或前端计时判断后端是否完成。

## 2. 新增浏览器User Timing

入口：frontend/src/api/requestTiming.js，由既有apiRequest在原流程边界调用。
名称格式：`invoice-api:<临时序号>:<固定方法>:<接口大类>:<阶段>`。
阶段：auth_wait、response_headers、response_body、total；detail仅有HTTP状态与固定结果枚举。
不记录完整URL、查询、run／document／batch ID、正文、Cookie、Token、Idempotency-Key或账号。
大类来自固定白名单，如memory、runs、documents；未知路径只标other，不复制原始路径。

仅保留最近40个已完成请求，最多160条measure；不新增服务、存储、上报、采样网络请求或长期轮询。
不支持User Timing时降级；clearTaskCache清理本模块measure，并拒绝该次清理前在途请求的迟到计时。
这里的清理复用现有登出、身份失效和账号上下文切换入口；不声称新增了独立租户切换功能。
其他库自己的Performance条目不删除。浏览器关闭／刷新后不恢复本模块历史，不作为审计事实源。

未来在明确授权启动／读取之后，可在开发者工具Performance的User Timing区域查看。
以下仅是读取当前浏览器现有条目的示例，不会发送网络请求；**本轮未执行**：

```javascript
performance.getEntriesByType('measure')
  .filter(entry => entry.name.startsWith('invoice-api:'))
  .map(entry => ({
    name: entry.name,
    duration_ms: Math.round(entry.duration * 10) / 10,
    status: entry.detail?.status,
    outcome: entry.detail?.outcome,
  }))
```

不要据此自动刷新、上传、审批、重试或新建提取任务。需要关联某一业务问题时，另从已授权请求读取可信Trace，
按项目diagnostics约定生成有界诊断包；不导出完整Network响应或原件到公开报告。

## 3. 本轮认领的已有性能diff

| 位置 | 执行前已有实现 | 本轮处理 |
| --- | --- | --- |
| Dashboard | 最多三路滚动读取，卡片完成即显示；分页20项并用next_cursor表达下限 | 保留，不增加完整扫描来算总量；不是新摘要API，不声称精确总数 |
| MemoryAdmissions | 列表／详情并行、去掉refresh后额外详情读取、当前来源预览复用 | 保留；P4同类分组不意味着减少后端每项查询 |
| ExtractionWorkbench | 最近运行／健康读取不串行阻塞主加载，预览按原件复用、取消与ObjectURL释放 | 保留，不添加原件持久缓存 |
| IndexGovernance | 详情先展示，Milvus健康独立读取，带代次与版本检查 | 保留；本轮仅继续收敛带版本链接首挂时的重复详情 |
| public-access/worker.mjs | 仅哈希静态资源允许浏览器private max-age，HTML／身份／API／原件仍no-store，共享CDN禁止缓存 | 保留，不新增CDN规则或发布Worker |
| 公网configure.py | 上一轮Access会话设置 | 保留，不作为本轮认证性能优化成果，不写云配置 |

上述均是当前工作区源码事实，不能据此证明线上已加载或性能改善。

## 4. 需进一步取证的路径

- 普通准入分页：list_admissions先读记录，再逐项_admission_item → _get_example → get_for_governance，具有N+1读取形态。
  现有get_many要求ExampleScope并过滤approved、is_reviewed、is_valid及字段／版本，不能代替pending／quarantined治理读取。
  若后续证据支持，应设计等价的可信租户批量治理读取并核对顺序、缺失404与权限；本轮不新增Port或改过滤。
- 首页仍通过有限列表展示数量下限，当前没有新增精确摘要；不通过扫全页优化表面数字。
- 身份恢复：应用accessToken路径逐请求等待UserManager；库内部是否共享刷新以及实际重复刷新需另核对，不先更换认证机制。
- API默认请求超时保留；不通过提高超时或扩大并发掩盖慢链路。
- 引擎保留pool_pre_ping、连接／语句／池等待超时；无执行计划／连接等待证据，不调pool_size、max_overflow或新增索引。
- 提取Worker源码空闲等待2秒；准入Worker默认配置2秒，实际部署值本轮未读取。保留有限领取、并发、退避和停止等待。
- 提取claim的Session事务在返回lease前结束，随后才进入Workflow／Provider调用；Checkpoint租约保护有必要的锁，不为提速移除。
  这不是全部数据库事务与运行中锁的实测证明，其他路径需专项证据。

## 5. 后续实测边界

当前只有静态证据，没有阶段耗时、数据库等待、p50／p95或网络请求下降实测。
后续若获准，优先有限只读请求与已存在日志；业务写入、模型、故障注入及压测须分别授权。
记录源码／镜像／入口、身份范围、时间窗口、实际次数、成功／失败及分层耗时；不能把不同版本混成一轮收益。
先确认是否属于身份、代理、网络、服务器、SQL、模型或渲染等待，再实施对应调整。
不新增监控平台、缓存数据库、长期监听或后台采样。
