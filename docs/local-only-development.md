# 仅本地开发

默认访问`http://127.0.0.1:15173`，Keycloak为`http://127.0.0.1:18080`，API为`http://127.0.0.1:8200`。
前端、API和身份服务均不再依赖公网备案域名。现有服务器数据库继续经database-tunnel访问，原件与派生文件仍保留本机。
这不是迁回旧本地数据库，不执行数据迁移，不重建账号或改变权限。

OCR现为独立可选容器，普通启动不启动OCR。需要辅助识别时显式运行：

```powershell
pwsh -NoProfile -File scripts/manage-intelligence.ps1 -Action start -IncludeOcr
# 业务已启动时单独准备OCR（auto：GPU优先，最多一次CPU回退）
pwsh -NoProfile -File scripts/manage-intelligence.ps1 -Action start-ocr -OcrDevice auto
```

容器内地址为`http://ocr:8080`，不映射宿主端口；模型复用只读缓存，restart=no。
OCR不可用不阻断可读视觉结果；不再主动启动宿主PaddleX进程。
镜像构建、GPU／CPU边界及停止方式见[可选OCR说明](optional-ocr-sources-2026-12-06.md)。

```powershell
pwsh -NoProfile -File scripts/manage-intelligence.ps1 -Action start
```

或者使用已有镜像：

```powershell
docker compose -f compose.local.yml up -d --no-build --pull never
```

`compose.local-only.override.yml`显式统一前端Authority、API Issuer与Keycloak Hostname。
前端登录仍使用Authorization Code＋PKCE及现有账号；旧公网Issuer签发的Token不能在本地Issuer下复用，需重新登录。
服务器三套数据库必须运行，否则SSH通道本身存活也不代表数据库可用。

本机前端的`/api/`由已有Nginx转发至API；原件、预览和下载继续执行租户、权限及短时授权校验。
发票项目没有封面地址业务，未新增可访问任意目标的图片代理，未批量改写数据库URL。
保持对象统一引用，浏览器通过本地API读取；不把公网域名替换规则混入InvoiceExtraction。

首次从公网切换时，须停止本项目public-tunnel、vercel-tunnel及vercel-gateway，再重建本地前端，
以本地Compose重建Keycloak／API及Worker；不删除容器卷，不使用down -v或数据库迁移。
后续公网模式仅在显式传入-PublicAccess时启用，本次不更新远端Vercel网站或服务器Caddy。

源码更新后API使用已有离线底座构建，前端构建使用锁文件及既有Docker层；不重建GPU依赖。
配置、测试和运行状态证据保存在artifacts/local-only-20261203，凭据和运行环境文件不入Git。
