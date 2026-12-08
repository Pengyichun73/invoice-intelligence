# Phase 7：部署与维护简化

日期：2026-12-08。基线：main，HEAD `2aea2d2e4bec1cd866517fecf48929aa7e8396ed`。
依据：[统一计划](implementation-plan.md)、[Phase 6交付](phase-6-report.md)、[进度](progress.md)。

## 1. 状态与进入条件

用户明确开始Phase 7。本阶段存在可实施脚本整理和运行／恢复设计任务，无需启停实际服务。
**依赖静态核对、显式Worker选择、旧OCR检查修正及旧备份范围保护已编码；运行模式与恢复手册已整理，工程及运行验证未执行。**
没有核对当前容器／ECS／队列／活动发布，不声称当前哪些组件可以立即安全关闭，不估算节省资源。
Phase 1–6未提交源码与文档全部保留，不借本阶段部署或恢复历史任务。

## 2. 任务与取舍

| 编号 | 实际处理 | 未完成或不适用 |
| --- | --- | --- |
| P7-01 运行模式 | 核对Compose、bootstrap、OIDC／Checkpoint、OCR及公网流程；在现有脚本用统一纯服务组合提供standard／daily／governance／evaluation，标准默认保持原范围，OCR与公网保持显式 | 不新增6套Profile、不删除公共依赖；专项模式仍可能初始化统一Provider，活动版本及真实资源未核验，不能承诺“最小内存模式” |
| P7-02 后台按需 | 原管理脚本增加start-workers／stop-workers白名单选择，使用已有镜像与no-deps；保留队列／租约；识别index-rebuild实际是投影兼容入口 | 不自动停止未选Worker，不重置队列／租约／幂等；未新增可靠Worker实时离线探测，等待状态仍由业务接口表达 |
| P7-03 备份恢复 | 整理云端三库、本机原件／对象证据、私有配置、镜像／权重和派生索引清单及协调顺序；为旧冷卷备份补远端通道／实际挂载／离线工具保护 | 未新增云端联合备份或执行恢复；历史演练不作为本轮灾备验收；逐库备份不是全局一致 |
| P7-04 条件性架构 | 保持当前混合拓扑、三库和Milvus，权衡记录在运行手册 | 无实时资源／性能证据，未合库、迁移、替换向量库或调整部署位置 |

## 3. 实际改动

| 文件 | 修改与入口 | 范围与依赖方向 |
| --- | --- | --- |
| scripts/runtime-workloads.ps1 | 新增Get-InvoiceWorkloadWorkers纯组合函数 | 只返回现有Worker服务名，无私有配置、网络或执行副作用 |
| scripts/manage-intelligence.ps1 | Workload参数仅用于start；显式start-workers／stop-workers及WorkerServices白名单；原start服务集合复用组合；移除容器OCR运行时拒绝“host OCR”的过时检查；IncludeOcr移到Compose创建网络之后 | 依赖纯组合函数与原Invoke-Compose／离线构建／ensure-invoice-ocr；worker-only不建镜像、不自动起依赖，使用当前模式Compose；保留默认standard |
| scripts/Start-InvitedPublicAccess.ps1 | 新增相同Workload选项，原API＋Worker步骤复用组合 | 保留原动态ECS、私有配置、部署指纹、Access／OIDC／源站验证和失败回收逻辑，不重建云资源或凭据 |
| scripts/backup-intelligence-state.ps1 | 停服前拒绝运行远端database-tunnel；确认3个本机数据库唯一且挂载目标卷；要求现有归档镜像，run时pull never；恢复基础服务只取原运行集合 | 将旧入口限制为本机旧拓扑快照，不把遗留本机卷冒充云库；不新增远端操作、删除卷或恢复执行 |
| docs/optimization/phase-7-operations.md | 依赖图、Worker矩阵、可复制命令、备份／恢复清单及保持拓扑决策 | 运维说明，不代表命令已执行或恢复已通过 |
| README、architecture、progress及本报告 | 同步入口、阶段状态与边界 | 不覆盖历史报告或声称线上已加载 |

本轮源码限运维脚本；不修改Entity、Schema、Workflow、API、Port、Repository、权限或数据库结构。
未新增依赖、云资源、Compose服务、计划任务或后台监听；没有改restart="no"。

## 4. 确认的旧问题与修正边界

统一脚本此前在start／start-ocr看到运行中的OCR容器即拒绝，并提示“停止容器后使用host OCR”；
而当前Start-ContainerOcr实际已调用容器ensure脚本。这是源码中残留的互斥检查，现已删除，不声称本轮重现启动错误。
IncludeOcr原先在主Compose up之前执行，本轮改为之后；仍用原GPU→CPU有界回退与可选失败警告。

旧备份固定本机3库卷、MinIO、原件、Milvus和etcd；默认当前混合拓扑3库位于服务器。
仅检查同名卷存在不能说明它保存当前事实。新保护在停止服务前核对远端通道及三库实际挂载；失败即拒绝。
旧脚本finally曾尝试启动固定名称基础容器，即使它们未包含在原运行集合；本轮只恢复交集。
它仍不是适配所有拓扑的完整备份器：固定卷、最低容器数、外部写入和跨库一致性限制保留在手册。

## 5. 操作边界与验证状态

已执行：计划／报告／Git阅读、脚本／Compose／bootstrap与Worker源码静态核对、人工差异检查。
未执行：测试生成／修改／运行、PowerShell解析器／构建／lint、docker config／inspect／启动／停止、CPU／GPU推理、模型、数据库／备份／迁移、云调用、提交推送或部署。
Git diff --check未报告空白字符错误；新增组合脚本未跟踪，阶段报告、手册、进度及架构文档仍受现有忽略规则影响。
该检查不证明PowerShell可执行或Compose运行成功，不改变Git忽略／暂存规则。
不引用历史设备或恢复成绩证明本阶段通过，不能称“已部署／已恢复／资源节约已验证”。

后续待授权验证（未创建测试）：
1. 参数合法性、standard集合兼容、各Workload只选择指定Worker、显式Compose模式与公网预检保持。
2. worker-only拒绝Build／附带启动，不启动依赖／迁移，不操作其他Compose项目；启动可消费旧队列须先确认边界。
3. 已运行OCR不再被旧host检查拒绝，IncludeOcr网络顺序及可选失败保持；本轮不要求CPU／GPU推理成功性验证。
4. 原本运行／停止Worker不被Workload隐式收敛，停止任务保留队列与fencing语义。
5. 旧备份远端通道、本机三库缺失／错挂载／工具镜像缺失时均在停服前拒绝；只恢复原运行集合。
6. 公网失败清理、本地／公网OIDC、restart手动属性和恢复清单完整性；真实备份／空目标恢复需独立授权及一致性方案。

## 6. 风险、回退及下一阶段

- API与Worker共用bootstrap，减少Worker不代表可关闭Milvus、存储、模型适配器或Checkpointer；实际健康／资源未核验。
- 新脚本未解析／运行验证；默认start仍沿用已有migration依赖，不能称任意start零数据库写入。
- 启动任意Worker可能消费原任务并触发Provider调用，evaluation尤其可能收费；本轮没有调用这些入口。
- Workload不自动停止已运行服务，storage-lifecycle长期暂停会积压保留策略任务，需明确维护窗口。
- 当前本地hybrid配置含历史SSH地址，动态解析仍属于原受邀启动入口；未修改云连接或确认当前IP。
- 缺完整云端三库＋对象联合备份入口与真实恢复证据；旧备份新增拒绝保护，不代表现有数据已经备份。
- 当前源码未发布、部署指纹可能不一致；docs沿用既有忽略规则，不绕过预检或强制暂存。
- R1／R3／R9、前面阶段未验证代码和业务效果／生产待验收范围保持。

回退：撤销本阶段4个脚本的对应差异及文档，移除runtime-workloads函数与两个调用；不整文件恢复此前用户改动。
无需数据库／历史事实回退。本轮没有服务状态变化，因此也没有自动恢复容器的必要或授权。

下一阶段Phase 8做全局静态收口，核对重复实现、未使用代码、权限／Schema和文档一致性，区分实现／验证／部署。
本阶段到此停止，不自动进入Phase 8、运行脚本、备份或启动服务。
