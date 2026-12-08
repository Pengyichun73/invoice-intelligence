# Phase 7：个人项目手动运行与恢复手册

日期：2026-12-08。以下依据当前源码和Compose静态整理，未检查当前容器、云实例、队列或活动索引的实时状态。
命令供后续明确授权的手动运维使用，本阶段没有执行。所有命令在项目根目录、PowerShell 7中运行。
首次使用这些新参数前仍需授权静态语法／配置及隔离验证；本文不把未运行脚本说成已验收。

## 1. 依赖范围与保持的拓扑

```mermaid
flowchart LR
    Local[本地浏览器] --> Frontend[本机前端]
    Invited[受邀公网浏览器] --> Access[Access / Worker / Vercel]
    Access --> Tunnel[Named Tunnel / 受限回环代理]
    Frontend --> API[本机API / Keycloak]
    Tunnel --> API
    API --> SSH[受限SSH数据库通道]
    Workers[选定的本机Worker] --> SSH
    SSH --> DB[服务器业务库 / Checkpointer / 认证库]
    API --> Objects[本机原件目录 / 私有对象存储]
    API --> Milvus[Milvus / etcd]
    Workers --> Objects
    Workers --> Milvus
    API -. 可选 .-> OCR[独立OCR容器]
    Workers -. 按各自Provider配置 .-> Models[现有模型 / Embedding / Reranker]
```

这是默认混合Compose的部署设计图，不是当前所有服务健康或公网已加载本轮源码的证明。
本地模式仍保留服务器三库，不能因为“本地浏览器”就备份本机遗留数据库卷代替服务器事实。
`compose.desktop.yml`及`-LocalBge`是另有依赖的兼容选择，不自动切换过去。

bootstrap统一组装Provider、Milvus适配器、对象存储、业务Repository及治理服务；API与提取运行器还有Checkpointer生命周期。
Compose依赖、当前索引维度／模型版本和运行发布均未重新核验，因此本轮**不缩减数据库、MinIO、etcd、Milvus或身份依赖**。
在线Provider和本地BGE模式不是可任意互换的资源开关；索引版本与维度须继续匹配。
OCR没有成为API强制depends_on；`compose.ocr-clients.yml`仅把需要的客户端接入独立内部OCR网络。

## 2. Worker组合（不新增Compose Profile）

`runtime-workloads.ps1`仅返回现有服务名；由原管理脚本负责实际操作。
默认`standard`兼容原范围，不自动更改用户习惯；以下选择只控制本次请求启动的Worker，其他共有依赖不缩减。

| Workload | Worker集合 | 使用范围及限制 |
| --- | --- | --- |
| standard（默认） | extraction-worker、invoice-segmentation-worker、memory-admission、conflict-reevaluation、transaction-analysis-worker、storage-lifecycle-worker | 原日常范围；不默认加evaluation-worker或index-rebuild |
| daily | extraction-worker、invoice-segmentation-worker | 新提取、审核恢复和批量拆分；未运行准入Worker时，候选／恢复可继续排队，不等于已准入 |
| governance | daily＋memory-admission、conflict-reevaluation | 来源／准入及冲突后台任务；不自动批准或发布。现有投影入口仍须显式选择 |
| evaluation | evaluation-worker | 专项评估队列；不保证无模型费用，也不包含日常提取Worker。API／认证／存储仍按原依赖存在 |

选择较小集合不会自动停止此前已运行的其他Worker；不能把Workload当成严格隔离或“只运行这些容器”。
所有Worker启动都可能消费既有队列，包括历史待处理项；本阶段没有检查它们或授权恢复旧图片。
原restart="no"保持，不新增开机启动、任务计划、调度或长期监听。脚本仅在用户手动调用后执行。

### 本地启动与按需Worker

```powershell
# 已配置的默认本地混合拓扑，使用现有镜像；不自动启动OCR
./scripts/manage-intelligence.ps1 -Action start -Workload daily

# 在已有依赖就绪后，显式启动准入与冲突Worker（可能消费原队列）
./scripts/manage-intelligence.ps1 -Action start-workers `
  -ComposeFile compose.local.yml `
  -WorkerServices @('memory-admission', 'conflict-reevaluation')

# 仅停止所选Worker，不停止API、数据库通道或其他项目
./scripts/manage-intelligence.ps1 -Action stop-workers `
  -ComposeFile compose.local.yml `
  -WorkerServices @('memory-admission', 'conflict-reevaluation')

# 已批准的专项评估才启动；不保证免费，也不自动停止它
./scripts/manage-intelligence.ps1 -Action start-workers `
  -ComposeFile compose.local.yml -WorkerServices @('evaluation-worker')
```

Worker-only入口不接受Build／RebuildDependencies／IncludeOcr／IncludeFrontend，使用`--no-deps --no-build --pull never`。
只停止白名单明确选择的服务，给60秒停止窗口；中途任务和租约仍需核对，强制终止后不等于服务端回滚。
默认start仍沿用原Compose的migration依赖，**可能执行既有迁移入口**；它不是“启动绝对零数据库写入”的承诺。
本轮没有调用start；worker-only不启动migration，不检查或修复数据库版本，依赖与库版本必须已就绪。
普通`update -Build`仍沿用离线应用底座逻辑；重建依赖是单独显式操作，不由Workload触发。

### 公网与OCR

```powershell
# 沿用原Access、OIDC、源站、部署指纹和动态ECS连接预检
./scripts/Start-InvitedPublicAccess.ps1 -Workload daily

# 与当前公网模式一致的Compose，只启动明确Worker
./scripts/manage-intelligence.ps1 -Action start-workers `
  -ComposeFile compose.invited-public.yml -WorkerServices @('memory-admission')

# 业务依赖已建立后显式启动可选OCR；默认GPU优先且有界CPU回退
./scripts/manage-intelligence.ps1 -Action start-ocr -OcrDevice auto

# 只关闭发票Named Tunnel
./scripts/Stop-InvitedPublicAccess.ps1

# 关闭发票公网与本机项目服务；不删除数据、不关闭共享ECS
./scripts/Stop-InvitedPublicAccess.ps1 -Full
```

普通start可以显式加`-IncludeOcr`；本轮将OCR启动移到主服务网络创建之后，删除旧宿主OCR排他检查。
复用已有CPU／GPU镜像和只读模型目录；缺少离线底座时失败，不下载模型／CUDA来兜底。
ensure-invoice-ocr保留原设备选择及一次回退，本轮不验证CPU／GPU推理，也不启动它们。
公网启动仍先运行原部署指纹与私有配置预检；工作区未发布可能使它拒绝启动，不绕过这个限制。
公网启动会按原规则查询／必要时启动已绑定ECS并启动项目三库，不等于只开一个Tunnel；默认停止仅关Tunnel。
本地hybrid override仍含历史SSH地址配置，不能据此保证本次最新地址有效；动态解析沿用受邀启动入口，不扩展云写入。

## 3. 后台任务暂停的实际含义

| Worker／入口 | 负责什么 | 未运行／暂停后的语义 |
| --- | --- | --- |
| extraction-worker | 领取提取与审核恢复，兼有原字段标注后台处理 | 已接收任务可能仍等待领取；不能重新登记发票来催进度 |
| invoice-segmentation-worker | 批量页面／票据边界处理 | 批量任务等待，不代表已拆分成功 |
| memory-admission | 准入评估、恢复及既有派生登记／清理协作 | 审核事实可已保存，准入或恢复仍pending；不把缺Worker当质量失败或已批准 |
| conflict-reevaluation | 已登记冲突的受控重评 | 冲突仍按服务端状态保留，不能绕过审批 |
| evaluation-worker | 已登记效果任务 | pending／running由服务端事实表达；停止不会让任务自动完成，启动可能继续原队列并收费 |
| transaction-analysis-worker | 独立交易分析队列 | 不影响已完成发票值，交易结果仍需原查询／复核 |
| storage-lifecycle-worker | 对象到期／清理任务 | 维护延迟不等于已删除；不能长期忽略保留策略，也不能为腾空间直接删原件 |
| index-rebuild兼容入口 | 转调index_projection执行受控投影／验证 | 不是自动全量重建或Alias切换；服务已有队列／租户配置要求，不随Workload默认启动 |

暂停和恢复须先核对已有工作、租约、attempt及next_attempt，不自动重置队列、revision或幂等键。
API状态未提供Worker心跳时，只能说明排队或尚未完成，不能推断Worker一定离线；本轮不新增不可靠“离线”探测。
已完成业务结果不因记忆／投影暂停改为failed。审批、激活和回滚仍由原显式操作执行。

## 4. 最小备份清单

| 优先级 | 内容／实际位置依据 | 保存与恢复要求 |
| --- | --- | --- |
| P0不可重建事实 | 服务器业务PostgreSQL，deploy/storage/compose.yml的business_data | 包含审核、CorrectionEvent、案例／准入、目录／索引注册、评估／任务／审计及对象元数据；验证恢复而非只看文件存在 |
| P0运行恢复 | 服务器Checkpointer库checkpoint_data | 必须与业务状态、租约及源码版本协调，不能独立取旧检查点覆盖新事实 |
| P0身份 | 服务器认证库auth_data及Keycloak版本／客户端配置 | 保留账号、角色及业务身份关系；Realm导出不等于完整认证数据库备份 |
| P0原件及不可重建证据 | 本机invoice_documents卷、私有object_storage_data及实际Bucket／对象引用 | 按当前存储元数据确认原件、冻结Gold、来源修订、发布凭证及需保留对象；PDF／派生文本不能代替原件 |
| P0私有配置 | 本机.env／.env.compose、secrets、受邀.data/invited-public、可信SSH公钥／绑定、服务器storage私有配置 | 私密离线备份，访问受限，不进Git、公开报告或截图；配置hash不能代替配置内容备份 |
| P1运行版本 | Git提交＋未提交差异／新文件、镜像ID与回退标签、Prompt／Schema／目录／索引及发布引用 | 当前阶段代码未提交，新文件与被忽略docs不会由Git历史自动保护；代码与部署状态分别记录 |
| P1离线依赖 | 应用依赖底座、OCR CPU／GPU运行底座及配置镜像、本地BGE镜像（若使用）、OCR与BGE权重目录 | 已有权重按版本hash复用，无需每轮复制；缺失时要明确恢复来源，不默认重新下载 |
| P2可重建派生 | Milvus／etcd及索引投影 | PostgreSQL是事实源，Milvus可重建；是否保存快照取决恢复时间和活动版本，重建前核对维度、成员、checksum及来源 |

不是所有派生对象都可随意丢弃：冻结Gold、来源修订和发布凭证可能是业务证据，须按其引用／保留策略保护。
本轮未读取实际卷、Bucket、原件数量、活动索引或云实例，以上位置来源是Compose设计而非实时盘点。
不公开数据库／对象存储，不共享数据库凭据；备份不是把私有文件上传到外部设计或评估服务。

## 5. 协调备份与恢复顺序

以下为维护方案，未新增远端备份执行器，也未执行备份／恢复：

1. 固定本轮源码／镜像／配置hash、业务活动引用、数据库版本和备份范围；记录原运行服务。
2. 维护窗口先关闭公网入口及其他写入入口，再停止生产写入／消费任务。停止Tunnel不等于本机API和Worker停止。
3. 在原事实源核对在途事务、队列、租约和Checkpointer；停止本机所有写入者也不自动证明云库没有其他写入者。
4. 选定跨库／对象一致性方案，在明确静止边界下分别保存业务、Checkpoint、认证及对象；逐库pg_dump自带事务一致不等于多库／对象全局一致。
5. 保存hash、范围、时间边界与部分失败状态。任一关键部分缺失不得标“完整备份成功”。备份期间凭证与原件同样受保护。
6. 恢复只到明确授权的空目录／空卷／隔离数据库，先校验hash和版本，不覆盖当前运行事实、不使用down -v或pg_restore --clean清空现库。
7. 恢复身份、业务库、Checkpoint及原件证据，核对同一恢复点的租户／资源引用和checksum；不自动重放待处理任务。
8. 最后核对／重建派生索引并检查活动发布依赖，不能因Milvus有向量就判定正式发布可用。
9. 原服务按记录恢复，先只读检查，再由维护者决定何时允许Worker消费与公网写入；不得恢复后直接补跑历史提取。

### 现有脚本适用范围

- `backup-intelligence-state.ps1`是旧的本机冷卷快照入口。新增保护会在运行database-tunnel或无法确认三库实际挂载时拒绝；不会把遗留本机卷当云库备份。
  它仍不是云端联合备份工具，仍有旧拓扑／固定卷／容器数量前提，恢复原运行服务也需另核验。
  仅显式Execute后才会停服，要求已有本地busybox镜像，不自动拉取；finally只考虑原运行容器，不额外拉起原本停止的基础服务。
- `backup-restore-drill.ps1`默认指向历史隔离验收项目，拥有隔离前缀和空目标保护，不应修改默认目标来对当前开发三库直接恢复。
- `branch_acceptance/shared_backup.py`及backup_cases是验收工具，不是当前生产灾备入口，不能把合成恢复证据当成真实业务恢复通过。
- 公网／本地stop不关闭共享ECS，也不保证停止服务器数据库；整机停机与计费需要另行授权。

## 6. 决策记录：保持拓扑，显式选择后台任务

状态：本轮授权范围内已编码、未运行验证。

决定：保持三PostgreSQL库、Milvus、原存储与现有认证拓扑，只在原脚本选择Worker组合及显式单项启停。
替代方案：新增多个Compose部署、合并数据库或切换向量库。暂不采用，因为缺实时资源／性能证据、涉及迁移与版本治理，维护成本更高。
收益预期：减少手动列服务名、澄清后台等待与备份范围；未测量内存／CPU节省，不承诺实际资源下降。
代价：API／Worker仍统一bootstrap，公共依赖不因Workload自动消失；缩小组合会积压未启动能力的任务。
失败策略：原预检、隐私与权限保持，缺依赖拒绝／报错，不自动下载依赖、改活动版本或扩大服务范围；原模式不匹配时先核对Compose。

下一步只在明确授权后做语法／配置及有限隔离启停验证；本阶段不执行，不自动进入Phase 8。
