[CmdletBinding()]
param(
    [ValidateSet('start', 'update', 'cleanup', 'start-ocr', 'status', 'stop',
        'start-workers', 'stop-workers')]
    [string]$Action = 'start',
    [switch]$Build,
    [switch]$RebuildDependencies,
    [switch]$IncludeFrontend,
    [switch]$PublicAccess,
    [switch]$LocalBge,
    [switch]$IncludeOcr,
    [switch]$KeepStopped,
    [ValidateSet('standard', 'daily', 'governance', 'evaluation')]
    [string]$Workload = 'standard',
    [ValidateSet('extraction-worker', 'invoice-segmentation-worker', 'memory-admission',
        'conflict-reevaluation', 'transaction-analysis-worker', 'storage-lifecycle-worker',
        'evaluation-worker', 'index-rebuild')]
    [string[]]$WorkerServices = @(),
    [ValidateSet('compose.local.yml', 'compose.local-public.yml', 'compose.desktop.yml',
        'compose.desktop-public.yml', 'compose.invited-public.yml')]
    [string]$ComposeFile,
    [ValidateSet('auto', 'gpu', 'cpu')][string]$OcrDevice = 'auto',
    [ValidateSet('migration', 'api', 'extraction-worker', 'invoice-segmentation-worker',
        'memory-admission', 'index-rebuild', 'conflict-reevaluation',
        'transaction-analysis-worker', 'storage-lifecycle-worker', 'evaluation-worker')]
    [string[]]$UpdateServices = @('api', 'extraction-worker', 'invoice-segmentation-worker')
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $PSScriptRoot 'runtime-workloads.ps1')
if ($KeepStopped -and $Action -ne 'update') {
    throw '-KeepStopped is only supported with -Action update.'
}
if ($PSBoundParameters.ContainsKey('Workload') -and $Action -ne 'start') {
    throw '-Workload is only supported with -Action start.'
}
if ($Action -in @('start-workers', 'stop-workers')) {
    if (-not $WorkerServices.Count) { throw 'Select explicit -WorkerServices.' }
    if (-not $ComposeFile) { throw 'Worker-only operations require an explicit -ComposeFile for the current running mode.' }
    if ($Build -or $RebuildDependencies -or $IncludeOcr -or $IncludeFrontend) {
        throw 'Worker-only operations cannot build images or start OCR/frontend.'
    }
} elseif ($WorkerServices.Count) {
    throw '-WorkerServices requires -Action start-workers or stop-workers.'
}
$RunRoot = Join-Path $ProjectRoot '.data\run'
$LogRoot = Join-Path $ProjectRoot '.data\logs'
$FrontendRoot = Join-Path $ProjectRoot 'frontend'
$ViteEntry = Join-Path $FrontendRoot 'node_modules\vite\bin\vite.js'
$compose = @(
    'compose', '-p', 'invoice-intelligence',
    '--env-file', (Join-Path $ProjectRoot '.env.compose'),
    '-f', (Join-Path $ProjectRoot 'docker-compose.yml'),
    '-f', (Join-Path $ProjectRoot 'compose.local-oidc.yml')
)
if ($LocalBge) {
    $compose += @('-f', (Join-Path $ProjectRoot 'compose.ocr.yml'),
        '-f', (Join-Path $ProjectRoot 'compose.ocr-clients.yml'))
    if ($PublicAccess) {
        $compose += @('-f', (Join-Path $ProjectRoot 'compose.vercel.yml'))
    }
} else {
    $desktopCompose = if ($PublicAccess) { 'compose.local-public.yml' } else { 'compose.local.yml' }
    $compose = @('compose', '-p', 'invoice-intelligence', '-f', (Join-Path $ProjectRoot $desktopCompose))
}
if ($ComposeFile) {
    if ($LocalBge -or $PublicAccess) {
        throw '-ComposeFile cannot be combined with -LocalBge or -PublicAccess.'
    }
    $compose = @('compose', '-p', 'invoice-intelligence', '-f',
        (Join-Path $ProjectRoot $ComposeFile))
}
$services = @(
    'postgres', 'postgres-checkpoint', 'postgres-auth', 'keycloak',
    'etcd', 'object-storage', 'milvus', 'api'
) + @(Get-InvoiceWorkloadWorkers -Workload $Workload)
if ($LocalBge) {
    $services += @('local-bge-embedding', 'local-bge-rerank')
} else {
    $services = @($services | Where-Object { $_ -notin @(
        'postgres', 'postgres-checkpoint', 'postgres-auth'
    ) }) + @('database-tunnel', 'frontend')
}
if ($PublicAccess) {
    $services += @('vercel-gateway', 'public-tunnel')
}
$applicationBuildServices = @(
    'migration', 'api', 'extraction-worker', 'invoice-segmentation-worker',
    'memory-admission', 'index-rebuild', 'conflict-reevaluation',
    'transaction-analysis-worker', 'storage-lifecycle-worker', 'evaluation-worker'
)
$ApplicationBuilder = 'invoice-intelligence-application'
$ApplicationImageLabel = 'io.invoice-intelligence.image-role=application'
$PreviousApplicationImages = @()
$ApplicationDependencyBase = 'invoice-intelligence-application-base:local'

if ($RebuildDependencies -and -not $Build) {
    throw '-RebuildDependencies requires -Build.'
}

function Start-ContainerOcr {
    try {
        $selected = & (Join-Path $PSScriptRoot 'ensure-invoice-ocr.ps1') -Device $OcrDevice -Build:$Build
        Write-Host "Container OCR: ready ($selected)"
    } catch {
        Write-Warning "OCR辅助容器未就绪；继续使用视觉与PDF文本层。$($_.Exception.Message)"
    }
}

function Test-Frontend {
    try {
        $response = Invoke-WebRequest -Uri 'http://127.0.0.1:15173/' -TimeoutSec 3 -UseBasicParsing
            return $response.StatusCode -eq 200 -and (
                $response.Content.Contains('/src/main.js') -or
                $response.Content.Contains('/assets/index-')
            )
    } catch {
        return $false
    }
}

function Test-PortOpen([int]$Port) {
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $connected = $client.ConnectAsync('127.0.0.1', $Port).Wait(1000)
        return $connected -and $client.Connected
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}

function Assert-LoopbackPortAvailable([int]$Port) {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $Port)
    try {
        $listener.Start()
    } catch {
        throw "Port $Port cannot be bound on 127.0.0.1; check Windows excluded TCP port ranges and listeners."
    } finally {
        $listener.Stop()
    }
}

function Get-ManagedProcess([string]$Name, [string]$Marker) {
    $pidFile = Join-Path $RunRoot "$Name.pid.json"
    if (-not (Test-Path -LiteralPath $pidFile -PathType Leaf)) { return $null }
    $record = Get-Content -LiteralPath $pidFile -Raw -Encoding UTF8 | ConvertFrom-Json
    try { $managedPid = [int]$record.pid } catch { throw "Invalid managed PID: $pidFile" }
    if ($managedPid -le 0 -or -not $record.started_at_ticks) {
        throw "Invalid managed process record: $pidFile"
    }
    $process = Get-Process -Id $managedPid -ErrorAction SilentlyContinue
    if ($null -eq $process) {
        Remove-Item -LiteralPath $pidFile -Force
        return $null
    }
    $started = [long]$record.started_at_ticks
    if ([math]::Abs($process.StartTime.ToUniversalTime().Ticks - $started) -gt 20000000) {
        Write-Warning "Stale PID record for $Name (PID reused); removing record: $pidFile"
        Remove-Item -LiteralPath $pidFile -Force
        return $null
    }
    $command = (Get-CimInstance Win32_Process -Filter "ProcessId=$managedPid").CommandLine
    if (
        [string]::IsNullOrWhiteSpace($command) -or
        $command.IndexOf($Marker, [StringComparison]::OrdinalIgnoreCase) -lt 0
    ) {
        throw "PID record does not identify this project's $Name process: $pidFile"
    }
    return $process
}

function Save-ManagedProcess([string]$Name, [Diagnostics.Process]$Process) {
    New-Item -ItemType Directory -Force -Path $RunRoot | Out-Null
    $record = @{
        pid = $Process.Id
        started_at_ticks = $Process.StartTime.ToUniversalTime().Ticks
    } | ConvertTo-Json
    [IO.File]::WriteAllText(
        (Join-Path $RunRoot "$Name.pid.json"),
        $record,
        [Text.UTF8Encoding]::new($false)
    )
}

function Stop-ManagedService([string]$Name, [string]$Marker) {
    $process = Get-ManagedProcess $Name $Marker
    if ($null -eq $process) { return }
    Stop-Process -Id $process.Id
    Remove-Item -LiteralPath (Join-Path $RunRoot "$Name.pid.json") -Force
}

function Wait-ForService([scriptblock]$Probe, [string]$Name, [string]$Marker, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (& $Probe) { return }
        if ($null -eq (Get-ManagedProcess $Name $Marker)) {
            throw "$Name process exited before it became ready; inspect .data/logs/$Name.stderr.log"
        }
        Start-Sleep -Seconds 2
    }
    throw "$Name did not become ready within $Seconds seconds; inspect .data/logs/$Name.stderr.log"
}

function Start-Frontend {
    $managed = Get-ManagedProcess 'intelligence-frontend' $ViteEntry
    if (Test-Frontend) { return }
    if ($null -ne $managed) {
        Wait-ForService { Test-Frontend } 'intelligence-frontend' $ViteEntry 45
        return
    }
    if (Test-PortOpen 15173) { throw 'Port 15173 is occupied by another service.' }
    if (-not (Test-Path -LiteralPath $ViteEntry -PathType Leaf)) {
        throw 'Missing frontend dependencies. Run npm install in frontend first.'
    }
    if (-not (Test-Path -LiteralPath (Join-Path $FrontendRoot '.env.acceptance') -PathType Leaf)) {
        throw 'Missing frontend/.env.acceptance.'
    }
    $node = (Get-Command node.exe -ErrorAction Stop).Source
    New-Item -ItemType Directory -Force -Path $LogRoot | Out-Null
    $process = Start-Process -FilePath $node -ArgumentList @(
        "`"$ViteEntry`"", '--mode', 'acceptance', '--host', '127.0.0.1',
        '--port', '15173', '--strictPort'
    ) -WorkingDirectory $FrontendRoot -RedirectStandardOutput (
        Join-Path $LogRoot 'intelligence-frontend.stdout.log'
    ) -RedirectStandardError (
        Join-Path $LogRoot 'intelligence-frontend.stderr.log'
    ) -WindowStyle Hidden -PassThru
    Save-ManagedProcess 'intelligence-frontend' $process
    try {
        Wait-ForService { Test-Frontend } 'intelligence-frontend' $ViteEntry 45
    } catch {
        Stop-ManagedService 'intelligence-frontend' $ViteEntry
        throw
    }
}

function Invoke-Compose([string[]]$Arguments) {
    & docker @compose @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Compose exited with code $LASTEXITCODE"
    }
}

function Invoke-Docker([string[]]$Arguments) {
    & docker @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Docker command exited with code $LASTEXITCODE"
    }
}

function Assert-LocalModelImages {
    foreach ($image in @('invoice-intelligence-local-bge-embedding:latest', 'invoice-intelligence-local-bge-rerank:latest')) {
        & docker image inspect $image --format '{{.Id}}' 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Missing local model image $image. Build it explicitly; application -Build will not download GPU dependencies."
        }
    }
}

function Get-ApplicationBuilder {
    $records = @(Invoke-Docker @('buildx', 'ls', '--format', '{{json .}}'))
    foreach ($line in $records) {
        $record = $line | ConvertFrom-Json
        if ($record.Name.TrimEnd('*') -eq $ApplicationBuilder) {
            if ($record.Driver -ne 'docker-container') {
                throw 'Application builder name is occupied by an unsupported driver; cleanup stopped.'
            }
            return $record
        }
    }
    return $null
}

function Get-ApplicationBuildBuilder {
    $dedicated = Get-ApplicationBuilder
    if ($null -ne $dedicated -and @($dedicated.Nodes).Count -gt 0 -and
        @($dedicated.Nodes | Where-Object { $_.Status -ne 'running' }).Count -eq 0) {
        return $ApplicationBuilder
    }
    $context = (@(Invoke-Docker @('context', 'show')) -join '').Trim()
    foreach ($line in @(Invoke-Docker @('buildx', 'ls', '--format', '{{json .}}'))) {
        $record = $line | ConvertFrom-Json
        if ($record.Name.TrimEnd('*') -eq $context -and $record.Driver -eq 'docker' -and
            @($record.Nodes).Count -gt 0 -and
            @($record.Nodes | Where-Object { $_.Status -ne 'running' }).Count -eq 0) {
            Write-Host '独立构建器未运行，使用当前 Docker 内置构建器；不下载 BuildKit。'
            return $context
        }
    }
    throw 'No running built-in builder for the current Docker context. Start Docker before building.'
}

function Get-ApplicationDependencyBase {
    foreach ($candidate in @($ApplicationDependencyBase, 'invoice-intelligence-api:latest')) {
        $imageId = @(& docker image inspect $candidate --format '{{.Id}}' 2>$null)
        if ($LASTEXITCODE -ne 0) { continue }
        $verify = Get-Content -LiteralPath (Join-Path $ProjectRoot 'docker\verify-application-dependencies.py') -Raw
        Get-Content -LiteralPath (Join-Path $ProjectRoot 'pyproject.toml') -Raw |
            & docker run --rm -i --network none --entrypoint python $imageId[0] -c $verify | Out-Host
        if ($LASTEXITCODE -ne 0) {
            throw 'Existing application dependencies do not match. Use -Build -RebuildDependencies for an explicit dependency rebuild.'
        }
        if ($candidate -ne $ApplicationDependencyBase) {
            Invoke-Docker @('image', 'tag', $imageId[0], $ApplicationDependencyBase)
        }
        return $ApplicationDependencyBase
    }
    throw 'No local application dependency base. Initial installation requires -Build -RebuildDependencies.'
}

function Build-ApplicationImage([string[]]$Targets) {
    $imageServices = if ($LocalBge) { $applicationBuildServices } else { @('api') }
    $script:PreviousApplicationImages = @(
        foreach ($service in $imageServices) {
            Invoke-Docker @('image', 'ls', '--no-trunc', '--quiet', '--filter', "reference=invoice-intelligence-${service}:latest")
        }
    ) | Select-Object -Unique
    $apiContainers = @(Invoke-Docker @('ps', '-aq', '--filter', 'label=com.docker.compose.project=invoice-intelligence',
        '--filter', 'label=com.docker.compose.service=api'))
    $current = if ($apiContainers.Count -gt 0) {
        @(Invoke-Docker (@('container', 'inspect', '--format', '{{.Image}}') + $apiContainers)) |
            Select-Object -Unique
    } else {
        @(Invoke-Docker @('image', 'ls', '--no-trunc', '--quiet', '--filter', 'reference=invoice-intelligence-api:latest'))
    }
    if (@($current).Count -gt 1) { throw 'API containers use different images; rollback selection stopped.' }
    $current = @($current)
    if ($current.Count -gt 0) {
        Invoke-Docker @('image', 'tag', $current[0], 'invoice-intelligence-api:rollback')
    }
    $builder = Get-ApplicationBuildBuilder
    $buildArguments = @('--label', $ApplicationImageLabel)
    $dockerfile = 'Dockerfile'
    if (-not $RebuildDependencies) {
        $base = Get-ApplicationDependencyBase
        $dockerfile = 'Dockerfile.application-update'
        $buildArguments += @('--build-arg', "BASE_IMAGE=$base")
    }
    $arguments = @('buildx', 'build', '--builder', $builder, '--load', '--pull=false') +
        $buildArguments + @('-f', $dockerfile, '-t', 'invoice-intelligence-api', '.')
    Invoke-Docker $arguments
    if ($RebuildDependencies) {
        Invoke-Docker @('image', 'tag', 'invoice-intelligence-api', $ApplicationDependencyBase)
    }
    # 默认Compose已共享API镜像；仅旧本地BGE入口仍需按服务名兼容标签。
    if ($LocalBge) {
        foreach ($service in ($Targets | Select-Object -Unique)) {
            if ($service -ne 'api') {
                Invoke-Docker @('image', 'tag', 'invoice-intelligence-api', "invoice-intelligence-$service")
            }
        }
    }
}

function Test-ApplicationImageExists([string]$ImageId) {
    & docker image inspect $ImageId --format '{{.Id}}' 2>$null | Out-Null
    return $LASTEXITCODE -eq 0
}

function Clear-ApplicationArtifacts {
    $allowedTags = @($applicationBuildServices | ForEach-Object { "invoice-intelligence-${_}:latest" })
    $allowedRepositories = @($allowedTags | ForEach-Object { $_ -replace ':latest$', '' })
    $usedImages = @(
        foreach ($containerId in @(Invoke-Docker @('ps', '-aq', '--no-trunc'))) {
            if ($containerId) {
                Invoke-Docker @('container', 'inspect', '--format', '{{.Image}}', $containerId)
            }
        }
    )
    $candidates = @($script:PreviousApplicationImages) + @(
        Invoke-Docker @('image', 'ls', '--no-trunc', '--quiet', '--filter', "label=$ApplicationImageLabel")
    )
    foreach ($imageId in ($candidates | Where-Object { $_ } | Select-Object -Unique)) {
        # 构建替换标签时旧 digest 可能已被 Docker 回收；清理应保持幂等并继续处理其他候选。
        if (-not (Test-ApplicationImageExists $imageId)) { continue }
        if ($imageId -in $usedImages) { continue }
        $details = (@(Invoke-Docker @('image', 'inspect', $imageId)) -join "`n") | ConvertFrom-Json
        $image = @($details)[0]
        $tags = @($image.RepoTags | Where-Object { $_ -and $_ -ne '<none>:<none>' })
        $foreignDigests = @($image.RepoDigests | Where-Object {
            $_ -and ($_.Split('@')[0] -notin $allowedRepositories)
        })
        if (@($tags | Where-Object { $_ -notin $allowedTags }).Count -gt 0 -or $foreignDigests.Count -gt 0) {
            continue
        }
        # 当前标签及所有运行/停止容器均保护；删除不使用force，避免并发启动时误删。
        if ($tags.Count -gt 0) { continue }
        Invoke-Docker @('image', 'rm', $imageId)
    }
    $builders = @()
    $dedicated = Get-ApplicationBuilder
    if ($null -ne $dedicated -and @($dedicated.Nodes).Count -gt 0 -and
        @($dedicated.Nodes | Where-Object { $_.Status -ne 'running' }).Count -eq 0) {
        $builders += $ApplicationBuilder
    }
    $context = (@(Invoke-Docker @('context', 'show')) -join '').Trim()
    foreach ($line in @(Invoke-Docker @('buildx', 'ls', '--format', '{{json .}}'))) {
        $record = $line | ConvertFrom-Json
        if ($record.Name.TrimEnd('*') -eq $context -and $record.Driver -eq 'docker' -and
            @($record.Nodes).Count -gt 0 -and
            @($record.Nodes | Where-Object { $_.Status -ne 'running' }).Count -eq 0) {
            $builders += $context
        }
    }
    foreach ($builder in ($builders | Select-Object -Unique)) {
        Invoke-Docker @('buildx', 'prune', '--builder', $builder, '--force',
            '--filter', 'type!=exec.cachemount', '--max-used-space', '2GB')
    }
}

function Complete-ApplicationBuild {
    try { Clear-ApplicationArtifacts }
    catch { Write-Warning 'Application cleanup did not complete; run -Action cleanup after checking Docker.' }
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Docker CLI is not available.'
}
if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot '.env.compose'))) {
    throw 'Missing .env.compose.'
}

# 仅注入当前进程及Docker子进程，不写入.env、命令行参数或日志。
if ($Action -in @('start', 'update', 'start-workers')) {
    $localKey = [Environment]::GetEnvironmentVariable('LOCAL_CODEX_API_KEY', 'User')
    if (-not [string]::IsNullOrWhiteSpace($localKey)) {
        $env:LOCAL_CODEX_API_KEY = $localKey
    }
    $localKey = $null
}

$compose += @('--profile', 'core', '--profile', 'auth', '--profile', 'vector', '--profile', 'object-storage')

Push-Location $ProjectRoot
try {
    switch ($Action) {
        'start-ocr' {
            Start-ContainerOcr
        }
        'start' {
            if ($LocalBge) { Assert-LocalModelImages }
            if ($Build) {
                Build-ApplicationImage $applicationBuildServices
            }
            Invoke-Compose (@('up', '-d', '--no-build', '--pull', 'never') + $services)
            if ($IncludeOcr) { Start-ContainerOcr }
            if ($PublicAccess) {
                Invoke-Compose @('exec', '-T', 'vercel-gateway', 'nginx', '-s', 'reload')
            }
            if ($Build) { Complete-ApplicationBuild }
            if ($IncludeFrontend -and $LocalBge) { Start-Frontend }
            Write-Host "OCR: $(if ($IncludeOcr) { 'container auxiliary' } else { 'not started; PDF text/vision continue' })"
            Write-Host "Workload: $Workload; unselected running workers are not stopped automatically."
            Invoke-Compose (@('ps', 'api') + @(Get-InvoiceWorkloadWorkers -Workload $Workload))
        }
        'start-workers' {
            Invoke-Compose (@('up', '-d', '--no-deps', '--no-build', '--pull', 'never') +
                @($WorkerServices | Select-Object -Unique))
            Write-Host 'Only selected workers requested; dependencies must already be ready. Worker startup may consume existing queues.'
        }
        'stop-workers' {
            Invoke-Compose (@('stop', '--timeout', '60') + @($WorkerServices | Select-Object -Unique))
            Write-Host 'Only selected workers stopped; queued work and data are retained. Check in-flight leases before maintenance.'
        }
        'update' {
            if ($UpdateServices.Count -eq 0) { throw 'Select at least one application service to update.' }
            $targets = @($UpdateServices | Select-Object -Unique)
            if ($Build) { Build-ApplicationImage $targets }
            Invoke-Compose (@(Get-InvoiceApplicationUpdateArguments -KeepStopped ([bool]$KeepStopped)) + $targets)
            if ($Build) { Complete-ApplicationBuild }
            if ($IncludeFrontend -and $LocalBge -and -not $KeepStopped) { Start-Frontend }
            Invoke-Compose (@('ps') + $targets)
        }
        'status' {
            Invoke-Compose @('ps')
            $ocrContainer = @(& docker compose --env-file .env.compose -f compose.ocr.yml --profile ocr ps --format '{{.Status}}' ocr 2>$null)
            Write-Host "Container OCR: $(if ($ocrContainer -match 'healthy') { 'ready' } else { 'optional/unavailable' })"
            Write-Host "Frontend 15173: $(if (Test-Frontend) { 'ready' } else { 'unavailable' })"
        }
        'cleanup' {
            Clear-ApplicationArtifacts
        }
        'stop' {
            Invoke-Compose @('stop')
            Stop-ManagedService 'intelligence-frontend' $ViteEntry
            & docker compose --env-file .env.compose -f compose.ocr.yml --profile ocr stop ocr | Out-Null
        }
    }
} finally {
    Pop-Location
}
