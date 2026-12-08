# 当前增量的工程验证与正确性核验

> 后续修正：用户已明确视觉优先与辅助异值展示规则，R9合成信号标准现已修正并通过定向验证。
> 最新行为和回归见[视觉主值与OCR提示](ocr-visual-priority-2026-12-08.md)；下文保留修正前首败和稳定工程轮次，不再表示R9仍未修复。

日期：2026-12-08。基线HEAD：`2aea2d2e4bec1cd866517fecf48929aa7e8396ed`，main与已有未提交改动保留。
用户本轮明确授权最新功能工程验证／正确性核验；测试与构建权限仅在此范围，不自动扩展到容器、模型、云或真实业务。
相关：[计划性验收流程](acceptance-flow-2026-12-08.md)、[Phase 8原剩余清单](phase-8-report.md)。

## 1. 当前结论

**最终工程回归通过；正确性整体尚未通过：R9旧OCR一致性信号已复现两条反例。**
统一机读结论：engineering_passed=true、correctness_passed=false、overall_status=blocked_correctness_r9。
汇总证据：artifacts/optimization-acceptance-20261208/verification-summary.json。
R9只证明信号层比较风险，不据此声称已有真实发票被自动误放，也不把工程通过等同业务准确率／生产就绪。
没有启停服务或容器、真实模型／OCR推理、真实原件上传／提取、数据库／云业务写入、迁移、提交推送或部署。

## 2. 首次失败与原因

首次稳定源码报告：artifacts/continuous-acceptance/20261208-102543-285484/report.json。
source_changed=false；后端3044通过、前端245通过／2失败；双构建通过；F通过；lint及部分浏览器操作失败。

| 首次发现 | 分类与处理 | 未改变的契约 |
| --- | --- | --- |
| 金额说明测试要求“本字段来源已核实”或旧“等待”文字 | 旧断言与P1已确认保守说明不一致。改为要求联合核对具体金额字段，并明确禁止伪称来源已核实 | 仍检查金额依赖、真实冲突及无需重复选择，未降低业务门禁 |
| workspace等待折叠内完整字段标题 | P2默认折叠后，旧用例没执行展开。显式展开并保留刷新后全部字段可读断言 | 不取消18字段访问或恢复检查 |
| console假定第一个h2永远是“记忆收益” | P5新增证据摘要，改为分别确认两个明确标题均存在；完整字段筛选前先显式展开 | 保留页面矩阵与字段筛选／溢出断言 |
| extraction_validation及旧夹具长行 | 按指定行拆分字符串／表达式，保持内容和行为 | 不调整规则／阈值 |
| 新定向浏览器中常驻警告挡住390px“原件”按钮 | 实现缺陷。NotificationCenter的提示卡片改为不拦截底层点击，关闭及动作按钮保留pointer-events | 不删除未知结果警告，不使用force click掩盖，不改API |
| 新Rerank定向测试初版夹具未满足Domain候选／score结构 | 测试夹具缺陷，使用现有候选和RetrievalScore契约纠正后执行真实评分分支 | 未Mock掉评分与当前上下文门禁 |

首次224工作台场景本身无页面异常／溢出，但随后交互断言失败，因此首轮整体必须保留failed。
新界面失败修正后，原正常点击步骤在真实构建上通过，不靠关掉警告或跳过断言。

## 3. R9实质发现

入口：EvidenceBasedExtractionValidator._ocr_signal，legacy无集中comparison时以规范化文本的最大模糊相似度判断一致。
默认阈值0.85；正常数字差异合成反例得到0.8888888888888888并返回passed；
分隔符删除反例规范化后得1.0并返回passed。相同编号对照得1.0，正常通过。
合成探针输出不含原件值、账号或远程响应。证据：artifacts/optimization-acceptance-20261208/r9-risk.json，passed=false。

这与“真正编号差异不应仅因高相似度被认定一致”的核验标准不符，保留为**未解决的正确性阻断**。
其默认OCR判定阈值和比较实现本轮未改；正式规则修改需先明确编号等价边界并补回归，不能通过提高分数、删除困难用例或反复运行取得通过。
本轮没有运行整票提取，不能判断风险在当前真实数据上的发生频率／整体路由或实际误放量。

## 4. 新增定向覆盖与执行器

- test_optimization_rerank：6种复用／不复用输入组合＋4种异常结果，执行真实模型建议后的评分与当前上下文门禁，Provider为AsyncMock。
- test_optimization_operations：四脚本解析、纯Worker组合及4个非法参数拒绝，共6项；Docker为抛错陷阱，不实际调用。
- requestTiming.test.js：4项，敏感路径不入记录、40请求上限、重复finish、旧在途清理、降级。
- test_acceptance_runner新增：被历史ignore忽略的测试源码也改变验收指纹，避免只绑定生产源码却漏测测试变化。
- optimization.browser.py：真实构建＋合成API，覆盖六层证据／重叠诊断、双主题390／1440、只读发布摘要、分组与固定revision、部分失败、503只读恢复、显式空值草稿和窄屏切换。
- run-acceptance.py接入新增核心用例与optimization-browser必需门禁；保留passed／regression／global原严格语义，扩大指纹覆盖实际测试源码。

定向浏览器复验：5组检查通过、page_errors=[]、3次预期拦截写入（2次批量决定＋1次领取），
real_business_writes=0、external_provider_calls=0。没有最终审核提交、真实准入或发布。
该证据位于artifacts/optimization-acceptance-20261208/feature-browser-fixed/report.json；双主题截图同目录。
它覆盖指定分支，不表示跨刷新账本、全部提交后断连、所有角色或所有状态都已验收。

## 5. 最终工程证据

最终执行器轮次：artifacts/continuous-acceptance/20261208-103950-002954/report.json。

| 检查 | 最终实际结果 |
| --- | --- |
| 后端pytest | 3061通过，0失败／错误／跳过；7条既有依赖警告 |
| 前端单测 | 251通过，0失败／跳过 |
| 生产构建／隔离构建 | 均通过 |
| 全库Ruff／F／限定E-I | 均通过，全库记录0问题 |
| 工作台／控制台浏览器 | 各224场景通过，无溢出／pageerror；后续恢复与确认检查通过 |
| 共享交互 | 嵌套弹窗、忙碌焦点、背景隔离、滚动恢复、焦点回退、错误摘要及短视口通过 |
| 治理浏览器 | 16场景通过，6次预期Mock写入 |
| 新增功能浏览器 | 5组检查通过，3次预期Mock写入；零真实业务写入／Provider调用 |
| 源码稳定性 | source_before等于source_after，source_changed=false |
| 原执行器字段 | passed=true、regression_passed=true、lint_clean=true；global_acceptance_passed=false、business_acceptance_passed=false |
| R9独立探针 | 一致编号对照通过，2条风险标准未通过；最终脚本退出码1，原首次证据另存r9-risk-first.json |

原执行器passed只表示该工程回归任务集合通过，不包含R9独立风险标准；统一汇总明确保留正确性未通过，不能只取passed展示全部通过。
global贯通、业务准确率与生产状态仍分别未执行；当前既有通过报告与本次指纹不同，未合并为新证据。

## 6. 前阶段剩余事项更新

| 原编号 | 本轮推进 | 仍未完成 |
| --- | --- | --- |
| O-01 工程基线 | 新源码全量回归／双构建／lint／浏览器通过，首败与修正保留 | 工程基线已建立；真实服务未验证 |
| O-02 R9 | 从静态风险推进为合成信号反例证实 | 比较规则尚未修复，整体正确性阻断 |
| O-03／04 缺失与格式等价 | 文案和原保守边界接受回归核对 | 自动分类／正式等价未实施，不扩权 |
| O-05 界面与未知结果 | 指定分组／部分失败／503／草稿链路通过并修正提示遮挡 | 409竞争、跨刷新、提交后断连、双人租约等仍需新增／真实中间件证据 |
| O-06 Rerank | 10个定向输入／异常组合通过，当前门禁仍阻断 | 完整bind多租户／版本／部分结果／取消及端到端效果需补齐 |
| O-07 独立收益 | 展示不误称收益的浏览器检查通过 | 新A/B/C、独立参考／完整泄漏核验、正式评分未执行 |
| O-08 性能 | 计时边界与原读取矩阵接受验证 | SQL／网络实测、准入N+1优化、池／Worker调优未做 |
| O-09 运维恢复 | 新参数／解析／纯组合已验证 | 实际容器、队列、备份拒绝路径运行、联合备份／恢复未执行 |
| O-10 持久化／发布 | 补齐执行证据与流程文档 | 未提交推送／部署；新源码及tests／docs忽略状态保持 |

## 7. 修改范围与回退

实际新增测试／探针：test_optimization_operations.py、test_optimization_rerank.py、requestTiming.test.js、optimization.browser.py、verify-optimization-risk.py。
调整既有测试：dataPresentation.test.js、workspace.browser.py、console.browser.cjs、test_acceptance_runner.py及一处既存测试长行。
执行器修改：run-acceptance.py及acceptance-style-scope.json。
生产代码修改仅NotificationCenter的点击穿透样式及两个Python模块的等价换行；未调整比较／评分／权限、Schema、Workflow或业务API。
文档同步README、architecture、项目状态／验收清单、progress与本报告／流程，历史记录保留。

回退只撤销本轮对应差异及新消费点，不整文件覆盖前面阶段代码；首次失败与风险证据应保留。
没有数据库／索引／原件／业务事实或服务状态需要回退，也没有自动部署／恢复授权。
下一步遵循V4阻断与流程门禁，不能跳过R9直接宣布全局通过或部署。
