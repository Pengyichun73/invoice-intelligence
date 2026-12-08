param(
    [switch]$VerifySetup,
    [switch]$IncludeOcr,
    [ValidateSet('standard', 'daily', 'governance', 'evaluation')]
    [string]$Workload = 'standard',
    [ValidateRange(30, 600)][int]$TimeoutSeconds = 300,
    [ValidateSet('http2', 'quic', 'auto')][string]$TunnelProtocol = 'auto'
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'runtime-workloads.ps1')
. (Join-Path $PSScriptRoot 'public-access/processes.ps1')
$configurationPath = Join-Path $InvoicePublicRoot 'cloud-config.json'
$config = Get-Content -LiteralPath $configurationPath -Raw -Encoding utf8 | ConvertFrom-Json
if (-not $config.infrastructureConfigured -or (-not $config.ready -and -not $VerifySetup)) { throw '入口资源或验收尚未完成，拒绝启动。' }
& (Join-Path $InvoiceProjectRoot '.venv/Scripts/python.exe') (Join-Path $PSScriptRoot 'public-access/preflight.py')
if ($LASTEXITCODE -ne 0) { throw '当前源码与已验证部署不同，拒绝启动旧版本入口。' }
$composePath = Join-Path $InvoiceProjectRoot 'compose.invited-public.yml'
$createdProcesses = [Collections.Generic.List[object]]::new()
$beforeRunning = @(docker ps --filter 'label=com.docker.compose.project=invoice-intelligence' --format '{{.Label "com.docker.compose.service"}}')
if ($LASTEXITCODE -ne 0) { throw '不能读取项目容器基线。' }
if (@($beforeRunning | Where-Object { -not $_ }).Count) { throw '项目容器缺少服务归属，未继续。' }
$connection = & (Join-Path $PSScriptRoot 'Resolve-InvoiceEcsConnection.ps1') -StartIfStopped -TimeoutSeconds $TimeoutSeconds
& (Join-Path $PSScriptRoot 'Prepare-InvoiceSshIdentity.ps1') | Out-Null
$connection = Get-Content -LiteralPath (Join-Path $InvoicePublicRoot 'connection.json') -Raw | ConvertFrom-Json
if ($connection.hostKeyAlias -notmatch '^invoice-intelligence-i-[a-zA-Z0-9]+$') { throw '不接受未经绑定的SSH别名。' }
Save-InvoicePrivateText (Join-Path $InvoicePublicRoot 'connection.env') "INVOICE_ECS_HOST=$($connection.serverAddress)`nINVOICE_ECS_HOST_KEY_ALIAS=$($connection.hostKeyAlias)`n"
$tool = Find-InvoiceManagedTool 'AlibabaCloud___CallCLI'
$command = 'docker compose --env-file /opt/invoice-intelligence-storage/.env -f /opt/invoice-intelligence-storage/compose.yml start postgres postgres-checkpoint postgres-auth'
$request = "aliyun ecs RunCommand --RegionId $($connection.region) --region $($connection.region) --InstanceId.1 $($connection.instanceId) --Type RunShellScript --ContentEncoding PlainText --Name invoice-storage-manual-start --CommandContent '$command' --Timeout 90"
$invocation = Invoke-InvoiceManagedTool $tool @{ command = $request }
if (-not $invocation.InvokeId) { throw '云端中间件启动未登记，未继续。' }
$deadline = [DateTime]::UtcNow.AddSeconds(110)
do {
    $results = @(Invoke-InvoiceManagedTool $tool @{ command = "aliyun ecs DescribeInvocationResults --RegionId $($connection.region) --region $($connection.region) --InvokeId $($invocation.InvokeId)"; x_output_jmespath_filter = 'Invocation.InvocationResults.InvocationResult[].{Status:InvocationStatus,ExitCode:ExitCode}' })
    if ($results.Count -eq 1 -and $results[0].Status -eq 'Success' -and $results[0].ExitCode -eq 0) { break }
    if ($results.Count -and $results[0].Status -in @('Failed','Timeout','Error','Cancelled','Terminated')) { throw '云端本项目中间件未启动。' }
    Start-Sleep -Seconds 2
} while ([DateTime]::UtcNow -lt $deadline)
if (-not $results.Count -or $results[0].Status -ne 'Success' -or $results[0].ExitCode -ne 0) { throw '云端本项目中间件启动超时。' }

function Invoke-InvitedCompose([string[]]$Arguments) {
    & docker compose -f $composePath @Arguments
    if ($LASTEXITCODE -ne 0) { throw '发票受邀Compose操作失败。' }
}
function Wait-InvitedHttp([string]$Uri, [int]$Seconds) {
    $until = [DateTime]::UtcNow.AddSeconds($Seconds)
    do {
        try { if ((Invoke-WebRequest $Uri -TimeoutSec 10).StatusCode -eq 200) { return } } catch { }
        Start-Sleep -Seconds 1
    } while ([DateTime]::UtcNow -lt $until)
    throw "本项目依赖未在规定时间内就绪：$Uri"
}

$oldKey = $env:LOCAL_CODEX_API_KEY
try {
    $managedKey = [Environment]::GetEnvironmentVariable('LOCAL_CODEX_API_KEY','User')
    if ($managedKey) { $env:LOCAL_CODEX_API_KEY = $managedKey }
    Invoke-InvitedCompose @('up','-d','--no-build','--pull','never','--wait','--wait-timeout','120','database-tunnel','etcd','object-storage','milvus','keycloak')
    $projectNetwork = 'invoice-intelligence_default'
    $networkExists = @(& docker network inspect $projectNetwork --format '{{.Id}}' 2>$null)
    if ($LASTEXITCODE -ne 0 -or $networkExists.Count -ne 1) { throw '发票Compose网络尚未建立，未启动OCR。' }
    $applicationServices = @('api') + @(Get-InvoiceWorkloadWorkers -Workload $Workload)
    Invoke-InvitedCompose (@('up','-d','--no-deps','--no-build','--pull','never','--wait','--wait-timeout','120') + $applicationServices)
    Write-Host "Workload: $Workload; unselected running workers are not stopped automatically."
    Wait-InvitedHttp 'http://127.0.0.1:8200/api/v1/health' 60
    Wait-InvitedHttp 'http://127.0.0.1:18080/realms/invoice-acceptance/.well-known/openid-configuration' 60
    $discovery = Invoke-RestMethod 'http://127.0.0.1:18080/realms/invoice-acceptance/.well-known/openid-configuration' -TimeoutSec 5
    if ($discovery.issuer -ne 'https://invoice.takagihub.online/realms/invoice-acceptance') { throw 'OIDC入口未切换到受邀域名。' }
    # OCR是可选辅助容器；GPU失败时脚本按CPU回退，最终不可用也不阻断视觉提取。
    if ($IncludeOcr) {
        try { & (Join-Path $PSScriptRoot 'ensure-invoice-ocr.ps1') -Device auto | Out-Host }
        catch { Write-Warning "OCR辅助容器未就绪；继续使用视觉与PDF文本层。$($_.Exception.Message)" }
    }
    $node = (Get-Command node.exe).Source
    $originScript = Join-Path $PSScriptRoot 'public-access/origin.mjs'
    $expectedOrigin = (& $node (Join-Path $PSScriptRoot 'public-access/inspect-origin.mjs') $configurationPath | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $expectedOrigin -notmatch '^[a-f0-9]{64}$') { throw '不能建立当前源站配置摘要。' }
    $existingOrigin = @(Get-InvoiceOwnedProcess $node @($originScript,$configurationPath))
    $listeners = @(Get-NetTCPConnection -LocalPort 18860 -State Listen -ErrorAction SilentlyContinue)
    if ($listeners.Count -and (-not $existingOrigin.Count -or @($listeners | Where-Object { $_.OwningProcess -ne $existingOrigin[0].ProcessId }).Count)) {
        throw '源站端口被非项目进程占用，未启动Tunnel。'
    }
    $originMarkers = @($originScript, $configurationPath)
    $origin = Start-InvoiceOwnedProcess 'origin' $node @($originScript, $configurationPath) $originMarkers
    if ($origin.created) { $createdProcesses.Add(@{ executable = $node; markers = $originMarkers }) }
    # 源站代理启动后需要读取私有配置并绑定回环端口，给出更宽的有界等待。
    Wait-InvitedHttp 'http://127.0.0.1:18860/__invoice_origin/ready' 45
    $originState = Invoke-RestMethod 'http://127.0.0.1:18860/__invoice_origin/ready' -TimeoutSec 3
    if ($originState.service -ne 'invoice-invited-origin-v1' -or $originState.fingerprint -ne $expectedOrigin) {
        throw '复用的源站版本或配置已过期；请显式关闭本项目源站后重新启动。'
    }
    $cloudflared = Join-Path $InvoicePublicRoot 'cloudflared.exe'
    if (-not (Test-Path -LiteralPath $cloudflared)) { throw '缺少项目连接器，先准备已有cloudflared可执行文件。' }
    $token = Join-Path $InvoicePublicRoot 'tunnel-token.txt'
    $markers = @('--token-file',$token,'--metrics','127.0.0.1:18861')
    $existingConnector = @(Get-InvoiceOwnedProcess $cloudflared $markers)
    $metrics = @(Get-NetTCPConnection -LocalPort 18861 -State Listen -ErrorAction SilentlyContinue)
    if ($metrics.Count -and (-not $existingConnector.Count -or @($metrics | Where-Object { $_.OwningProcess -ne $existingConnector[0].ProcessId }).Count)) {
        throw '连接器就绪端口被其他进程占用。'
    }
    $protocols = if ($TunnelProtocol -eq 'auto') { @('http2', 'quic') } else { @($TunnelProtocol) }
    $connector = $null
    foreach ($protocol in $protocols) {
        # 协议不同即属不同进程，避免复用上一协议的连接器。
        $protocolMarkers = $markers + @('--protocol',$protocol)
        $connector = Start-InvoiceOwnedProcess 'cloudflared' $cloudflared @('tunnel','--no-autoupdate','--protocol',$protocol,'--metrics','127.0.0.1:18861','run','--token-file',$token) $protocolMarkers
        if ($connector.created) { $createdProcesses.Add(@{ executable = $cloudflared; markers = $protocolMarkers }) }
        # 连接器可能被边缘超时中断；有界自恢复后再继续。
        $protocolReady = $false
        try { Wait-InvoiceOwnedProcessReady $cloudflared $protocolMarkers 'http://127.0.0.1:18861/ready' 90 $protocol | Out-Null; $protocolReady = $true } catch { }
        if ($protocolReady) { break }
        if ($connector.created) {
            Stop-InvoiceOwnedProcess $cloudflared $protocolMarkers
            $createdProcesses.Remove(@{ executable = $cloudflared; markers = $protocolMarkers })
        }
        Write-Output "连接器协议${protocol}未就绪，尝试下一协议。"
    }
    if (-not $connector) { throw '连接器未能建立。' }
    # 远端到本机回环的真实链路校验。源站要求Service Token与回源键，
    # 未带凭据返回403属于正确行为，不能作为就绪判据。
    $serviceToken = Get-Content (Join-Path $InvoicePublicRoot 'service-token.json') -Raw | ConvertFrom-Json
    $originKey = (Get-Content (Join-Path $InvoicePublicRoot 'origin-key.txt') -Raw).Trim()
    $sourceHeaders = @{
        'CF-Access-Client-Id' = $serviceToken.client_id
        'CF-Access-Client-Secret' = $serviceToken.client_secret
        'x-invoice-origin-key' = $originKey
    }
    $sourceReady = $false
    $sourceDeadline = [DateTime]::UtcNow.AddSeconds(90)
    do {
        try {
            $probe = Invoke-WebRequest 'https://origin-invoice.takagihub.online/api/v1/health' -Headers $sourceHeaders -TimeoutSec 10 -UseBasicParsing
            if ($probe.StatusCode -eq 200) { $sourceReady = $true; break }
        } catch { }
        Start-Sleep -Seconds 2
    } while ([DateTime]::UtcNow -lt $sourceDeadline)
    if (-not $sourceReady) { throw '公网源站回环未在规定时间内就绪。' }
    Write-Output '发票Named Tunnel已连接。入口：https://invoice.takagihub.online；Access资格与原业务账号权限均需通过。'
} catch {
    foreach ($process in @($createdProcesses)) {
        # 只回收本次创建且仍存活的进程；已被系统回收的不再重复处理。
        try { Stop-InvoiceOwnedProcess $process.executable $process.markers } catch { Write-Warning "回收进程失败：$($_.Exception.Message)" }
    }
    # 按服务保存运行基线：Compose替换原运行容器后，新ID仍属于原运行服务，不能回收。
    $nowRunning = @(docker ps --no-trunc --filter 'label=com.docker.compose.project=invoice-intelligence' --format '{{.ID}} {{.Label "com.docker.compose.service"}}')
    if ($LASTEXITCODE -ne 0) { throw '不能确认失败回收的容器归属，未停止容器。' }
    $started = @(foreach ($row in $nowRunning) {
        $parts = $row -split ' ', 2
        if ($parts.Count -ne 2 -or -not $parts[1]) { throw '项目服务归属不完整，未停止容器。' }
        if ($parts[1] -notin $beforeRunning) { $parts[0] }
    })
    if ($started.Count) {
        & docker stop @started | Out-Null
        if ($LASTEXITCODE -ne 0) { throw '本次新增项目服务未能完全回收，请检查容器状态。' }
    }
    throw
} finally { $env:LOCAL_CODEX_API_KEY = $oldKey; $managedKey = $null }
