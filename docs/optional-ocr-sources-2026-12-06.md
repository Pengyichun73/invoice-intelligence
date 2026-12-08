# 可选OCR与多源证据适配

## 实施范围与规则

本次根据用户提供的多源文档方案适配发票业务。保留原件校验、固定18字段Entity、
Workflow节点和路由、租户与审核事实；不引入参考项目的入库任务、数据库或发布规则。
发票系统有视觉模型，因此不会因整份无OCR文字而停止批次；是否需要人工审核取决于当前视觉与业务证据。

| 来源或情况 | 当前处理 |
| --- | --- |
| 当前视觉模型结果 | 主要数据来源；仍检查字段可读性、唯一候选、类型及业务规则 |
| OCR分数低于0.5（默认） | 在辅助产物保存、比较和文本复核前丢弃 |
| OCR离线、异常、空结果、纯OCR绑定未决 | 辅助不可用或候选状态，不单独阻断视觉结果 |
| 已接受且有定位的OCR与视觉实际异值 | 保留冲突，不自动改写视觉值，继续审核／受控复核 |
| PDF内嵌文本 | 逐页读取、最少30有效字符，最多200000字符；无坐标、无模型分数 |
| PDF与已有视觉值等价 | 明确标签／值的正向文字支持，不生成定位框、不产生替代业务值 |
| PDF文字与视觉不同 | 不据此改写视觉结果；不能把文本层当像素证据 |
| 旧OCR Provider未提供分数 | 保留既有兼容，但不声称通过分数门槛；已评分观察按同一阈值过滤 |

目录、案例准确性验收的`ocr_optional`检查带`available`状态，始终不是收费验收的OCR硬前置。
记忆效果评估允许无OCR，保存并恢复成功的视觉基线，汇总保留OCR状态维度；
两配对变体的OCR可用性必须一致，不能把PDF文字计为OCR健康，也不能将未启用OCR解释成OCR带来收益。
Gold、来源完整性、费用确认及发布审批规则保持原状，人工标注仍须原图、页码和权限校验。

## 代码入口与数据流

- `processor.py`：读取PDF文本并渲染当前页面；`VisionImage.text_layer`仅作短期传递。
- `pdf_text.py`：转换为无定位辅助观察；不进入字段位置关联。
- `paddlex_http.py`：原有协议／坐标／响应检查与有限重试，默认0.5分过滤；不继承环境代理或跟随重定向。
- `vision_extraction.py`：视觉主结果不由OCR覆盖，低分在保存前过滤；旧Provider同样处理。
- `multi_source_ocr_comparison.py`：保留真实冲突，区分纯辅助绑定未决与视觉本身歧义；PDF只作正向文字支持。
- `extraction_validation.py`：无OCR时不要求OCR字段关联或多源印证，三项金额仍需独立可读视觉值及勾稽一致。
- `catalog_accuracy_validation.py`、`memory_accuracy_validation.py`、`memory_benefit_evaluation.py`及汇总：OCR从必选前置改为可观察辅助。
- `field_alias_annotations.py`：OCR失败返回空辅助框，人工框选继续；不跳过当前原件归属／页码校验。
- `bootstrap.py`：统一组装Provider和阈值，OCR框／就绪检查指向真正OCR，不能指向PDF文本Provider。

## 容器、镜像与手动启停

API／Worker不安装Paddle或CUDA。OCR服务位独立，CPU/GPU只运行一种：

| 项目 | 配置 |
| --- | --- |
| 服务地址 | `http://ocr:8080/ocr`，宿主无端口映射 |
| 网络 | `invoice-intelligence_ocr-private`，internal=true；仅API及识取相关Worker加入 |
| 模型 | `.data/paddlex-cache/official_models`只读挂载`/models`，显式指向两个PP-OCRv6_small目录 |
| 资源 | 2 CPU，CPU内存2GiB／GPU内存3GiB，临时目录256MiB，GPU显存不由内存限制保证 |
| 启动 | 仅显式命令，restart=no；不扫描原件或自动恢复历史提取 |
| 设备回退 | auto在启动时检查GPU，失败时一次CPU兜底；文件处理中不换设备重复识别 |

本机已有同版本CPU/GPU依赖镜像；本轮为其保留发票专属离线底座标签
`invoice-intelligence-ocr-runtime:cpu`与`:gpu`，分别来自原有本地镜像层。
`Dockerfile.runtime`只复制当前pipeline和项目标签，无Paddle／CUDA下载；
配置镜像为`invoice-intelligence-ocr:local`与`:gpu`。保留`Dockerfile`／`Dockerfile.gpu`作为显式依赖重建配方，
正常脚本不调用；缺少底座时明确失败，不自动拉取。启动也不会下载模型。
普通`-Build`更新应用，不隐式运行OCR；显式OCR构建只更新配置镜像。

```powershell
# 正常业务启动并显式开启可选OCR
pwsh -NoProfile -File scripts/manage-intelligence.ps1 -Action start -IncludeOcr

# 已有业务网络时，仅准备OCR（不创建提取Run）
pwsh -NoProfile -File scripts/manage-intelligence.ps1 -Action start-ocr -OcrDevice auto

# 仅停止OCR，保留镜像、模型及业务容器
docker compose --env-file .env.compose -f compose.ocr.yml --profile ocr stop ocr

# 受邀公网入口需要OCR时显式附加
pwsh -NoProfile -File scripts/Start-InvitedPublicAccess.ps1 -IncludeOcr
```

CPU/GPU覆盖文件、OCR服务和客户端网络已接入本地、桌面、旧公网及受邀公网入口。
原件、数据库和云模型凭据不挂载到OCR；仅客户端保留原有业务网络与权限。
未修改自动启动策略，未启动服务、提取图片、恢复旧Run或更改业务数据。

## 验证与运行边界

只使用合成数据、Mock Provider和静态Compose解析；按用户要求不启动GPU／CPU OCR服务验证推理。
最终后端3044项测试通过（7条既存依赖弃用警告），前端247项测试与生产构建通过；
7种Compose组合和四份PowerShell脚本静态解析通过。
源码及本轮测试Ruff通过，全库F类为零。全库规范仍有既存的
`tests/test_branch_acceptance_safety.py:132`一处长行，本轮保留。
CPU/GPU配置镜像已通过network=none构建，未运行推理；这不等于设备成功性验收。
完整回归报告为`.data/ocr-adaptation-report.json`，最终日志为
`.data/ocr-adaptation-final-pytest.log`、`.data/ocr-adaptation-final-frontend-tests.log`和
`.data/ocr-adaptation-final-frontend-build.log`；历史失败日志保留在`.data/ocr-adaptation-*.log`。
适配阶段未重新部署API／Worker；后续已按用户指令通过原离线更新入口加载到API及七个Worker，
使用compose.invited-public.yml保留当前公网身份配置，部署时健康检查通过，Run／模型调用及提取队列保持。
历史Run不会自动重算，OCR设备推理仍未在本轮验证。

独立静态审查发现纯OCR未决阻断、旧Provider低分漏滤、PDF误计OCR健康三项问题，
已分别补修并新增回归。保留真实已接受来源冲突与原视觉歧义，不以“可选”跳过业务完整性。
