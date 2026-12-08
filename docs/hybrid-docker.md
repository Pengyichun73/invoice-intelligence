# 本机应用与服务器数据库

2026-12-03默认切为`compose.local.yml`，本地前端15173、身份18080、API8200。
管理脚本不再默认开启公网，前端和API的OIDC统一本地地址；服务器数据库及受限SSH连接保留。
下列公网操作记录保留为历史／显式可选方式，当前启动及切换请按[仅本地开发](local-only-development.md)执行。

## 服务分布

服务器 `i-f8zdkt01e78n6tgww1al` 位于河源，4 vCPU／8GB 内存，部署目录为
`/opt/invoice-intelligence-storage`，Compose 项目名为 `invoice-intelligence-storage`。
该项目只包含 PostgreSQL 业务库、检查点库和身份库，内存上限合计 2304MiB。
数据分别写入独立命名卷，不与服务器其他项目共享数据库或卷。

本机公网入口使用 `compose.local-public.yml`：前端 Nginx、Python API／Worker、Keycloak、Milvus、etcd、
MinIO 和 SSH 隧道运行于本机 Docker；OCR使用独立可选容器，不再启动宿主终端进程。
原件及派生文件保留在本机 `invoice-intelligence_invoice_documents` 卷，
MinIO 数据仍在 `invoice-intelligence_object_storage_data` 卷。
本机 MinIO 不发布宿主机端口，只允许应用容器经 Docker 内网访问。

## 连接边界

服务器三套数据库只绑定 `127.0.0.1:15432`、`15433`、`15434`，没有公开数据库端口。
本机 `database-tunnel` 容器通过 SSH 建立压缩加密连接，向 Docker 内网提供
`database-tunnel:5432`、`5433`、`5434`。隧道本身不发布宿主机端口。
服务依赖及数据库地址均已改为该隧道，默认不会启动本地三套 PostgreSQL。

项目独立 SSH 私钥与可信主机公钥位于本机 `secrets/`，以只读 secret 挂载到隧道容器。
服务器授权项限制为三个数据库目标端口，并禁止以该密钥执行远程命令。
开启严格主机公钥核验、连接保活和自动重启，不关闭主机身份检查。
不要把 `secrets/`、数据库归档或私钥提交到 Git。

## 日常启动

服务器 SSH 中运行：

```sh
docker compose --env-file /opt/invoice-intelligence-storage/.env -f /opt/invoice-intelligence-storage/compose.yml up -d --pull never
```

本机项目根目录运行：

```powershell
docker compose -f compose.local-public.yml up -d --no-build
docker compose -f compose.local-public.yml exec -T vercel-gateway nginx -s reload
docker compose -f compose.local-public.yml ps
```

主前端为 `https://invoice.takagihub.online`，本机前端为 `http://127.0.0.1:15173`，API 为 `http://127.0.0.1:8200`，
Keycloak 为 `http://127.0.0.1:18080`。原有 `manage-intelligence.ps1` 默认也使用此公网混合入口。
公网前端与本机前端镜像均使用主域名 OIDC 地址，账号角色仍来自迁移后的身份库。
OCR并非必需；可显式使用 `scripts/manage-intelligence.ps1 -Action start-ocr`，
或受邀入口启动时加`-IncludeOcr`。默认GPU优先、启动失败回退一次CPU，离线不阻断视觉证据。
最新网络、镜像及质量过滤边界见[可选OCR说明](optional-ocr-sources-2026-12-06.md)。

更新 Python 代码后构建一次 API 镜像，再更新相应容器；更新前端后构建一次前端镜像：

```powershell
docker compose -f compose.local-public.yml build api frontend
docker compose -f compose.local-public.yml up -d --no-build
```

`compose.local.yml` 为不使用公网网关的本机入口，不与公网入口同时运行。
当前运行入口为 `compose.local-public.yml`；公网使用服务器 Caddy 固定源站与独立 SSH 反向通道，
通道重连后不需要同步 Vercel 目标或修改主域名 DNS。详细边界见[公网入口说明](public-access.md)。

## 在服务器停止本项目

在服务器 SSH 任意目录执行：

```sh
docker compose --env-file /opt/invoice-intelligence-storage/.env -f /opt/invoice-intelligence-storage/compose.yml stop
```

该命令只停止本项目三个数据库容器，保留数据库卷，不停止 Docker 服务或其他项目。
数据库停止期间本机应用无法正常访问业务、检查点或账号数据；重新执行服务器启动命令即可恢复。
不要使用 `down -v` 或全局容器／卷清理命令。

## 数据与运行边界

迁移前已导出三套本地数据库的自定义格式备份，保存于被 Git 忽略的
`artifacts/hybrid-deployment/`。数据仅恢复到本项目服务器新建空库，恢复使用单事务。
本地原数据库卷保留，原数据库容器停止，避免本地与服务器同时接收应用写入。
迁移摘要及逐表行数核验记录保存在该目录，不包含发票正文或密码。
本次核对结果：业务库 115 张表／52458 行，检查点库 4 张表／17173 行，
身份库 89 张表／8547 行；迁移前后各表行数摘要一致。该核对不等于逐字段业务验收。

服务器备份不包含本机原件、MinIO 及 Milvus 数据，本机文件卷仍需独立备份。
网络中断或服务器停止会使数据库访问失败；本机离线时前端、原件及 OCR 不可用。
Embedding／Reranker 使用硅基流动，BGE 不强制启动。旧索引不会因数据库迁移自动变为
新模型索引，候选重建及治理发布仍按既有流程执行。
