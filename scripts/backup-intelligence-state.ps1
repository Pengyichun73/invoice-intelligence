[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$BackupDirectory,
    [switch]$Execute
)

$ErrorActionPreference = 'Stop'
$project = 'invoice-intelligence'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$directory = [IO.Path]::GetFullPath($BackupDirectory)
$requiredVolumes = @(
    'invoice-intelligence_postgres_business_data',
    'invoice-intelligence_postgres_checkpoint_data',
    'invoice-intelligence_postgres_auth_data',
    'invoice-intelligence_object_storage_data',
    'invoice-intelligence_invoice_documents',
    'invoice-intelligence_milvus_data',
    'invoice-intelligence_etcd_data'
)

function Invoke-Docker([string[]]$Arguments) {
    & docker @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Docker 命令失败：$($Arguments[0])" }
}

if (-not $Execute) { throw '备份会短暂停止服务；确认后须显式提供 -Execute。' }
if (Test-Path -LiteralPath $directory) { throw '备份目标已存在，拒绝覆盖。' }
$running = @(& docker ps --filter "label=com.docker.compose.project=$project" --format '{{.ID}}')
if ($LASTEXITCODE -ne 0 -or $running.Count -lt 10) { throw '运行容器不完整，拒绝备份。' }
# 本入口只支持三库均位于本机的旧拓扑，不能把遗留卷冒充云端当前事实。
$remoteTunnel = @(& docker ps --filter "label=com.docker.compose.project=$project" --filter 'label=com.docker.compose.service=database-tunnel' --format '{{.ID}}')
if ($LASTEXITCODE -ne 0) { throw '无法确认数据库拓扑，未停止任何服务。' }
if ($remoteTunnel.Count) { throw '当前使用远端数据库通道；此脚本不能备份云端三库，请按运行与恢复手册协调备份。' }
foreach ($database in @(
    @{ Service = 'postgres'; Volume = 'invoice-intelligence_postgres_business_data' },
    @{ Service = 'postgres-checkpoint'; Volume = 'invoice-intelligence_postgres_checkpoint_data' },
    @{ Service = 'postgres-auth'; Volume = 'invoice-intelligence_postgres_auth_data' }
)) {
    $databaseIds = @(& docker ps --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=$($database.Service)" --format '{{.ID}}')
    if ($LASTEXITCODE -ne 0 -or $databaseIds.Count -ne 1) {
        throw "本机数据库归属未确认：$($database.Service)，未停止任何服务。"
    }
    $mounts = & docker inspect $databaseIds[0] --format '{{json .Mounts}}' | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or @($mounts | Where-Object {
        $_.Type -eq 'volume' -and $_.Name -eq $database.Volume -and $_.Destination -eq '/var/lib/postgresql/data'
    }).Count -ne 1) { throw "数据库实际挂载与备份范围不同：$($database.Service)，未停止任何服务。" }
}
foreach ($volume in $requiredVolumes) {
    $null = & docker volume inspect $volume 2>$null
    if ($LASTEXITCODE -ne 0) { throw "缺少卷：$volume" }
}
& docker image inspect busybox:latest --format '{{.Id}}' 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { throw '缺少本地归档工具镜像busybox:latest，未自动下载或停止服务。' }
$images = @(& docker inspect @running --format '{{.Name}} {{.Image}}')
if ($LASTEXITCODE -ne 0) { throw '无法读取运行镜像清单。' }
$configFiles = @('.env', '.env.compose', 'docker-compose.yml', 'compose.local-oidc.yml')
$configHashes = [ordered]@{}
foreach ($name in $configFiles) {
    $path = Join-Path $root $name
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "缺少配置文件：$name" }
    $configHashes[$name] = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
}

New-Item -ItemType Directory -Path $directory | Out-Null
$stopped = $false
try {
    $stopped = $true
    Invoke-Docker -Arguments (@('stop', '--time', '60') + $running)
    $stillRunning = @(& docker ps --filter "label=com.docker.compose.project=$project" --format '{{.ID}}')
    if ($LASTEXITCODE -ne 0 -or $stillRunning.Count) {
        throw '仍有本项目容器运行，拒绝归档非一致状态。'
    }
    foreach ($volume in $requiredVolumes) {
        $file = "$volume.tgz"
        Invoke-Docker -Arguments @(
            'run', '--rm', '--pull', 'never',
            '--mount', "type=volume,source=$volume,target=/source,readonly",
            '--mount', "type=bind,source=$directory,target=/backup",
            'busybox:latest', 'tar', '-czf', "/backup/$file", '-C', '/source', '.'
        )
    }
} finally {
    if ($stopped) {
        $infrastructure = @(
            'invoice-intelligence-postgres-1',
            'invoice-intelligence-postgres-checkpoint-1',
            'invoice-intelligence-postgres-auth-1',
            'invoice-intelligence-etcd-1',
            'invoice-intelligence-object-storage-1'
        )
        $originalInfrastructure = @($running | Where-Object {
            $name = (& docker inspect $_ --format '{{.Name}}').TrimStart('/')
            $name -in $infrastructure
        })
        foreach ($containerId in $originalInfrastructure) {
            & docker start $containerId | Out-Null
            if ($LASTEXITCODE -ne 0) { Write-Warning "未能重启原基础容器 $containerId" }
        }
        $deadline = (Get-Date).AddMinutes(3)
        while ((Get-Date) -lt $deadline) {
            $health = @($originalInfrastructure | ForEach-Object {
                & docker inspect $_ --format '{{.State.Health.Status}}'
            })
            if (@($health | Where-Object { $_ -ne 'healthy' }).Count -eq 0) { break }
            Start-Sleep -Seconds 3
        }
        if (@($health | Where-Object { $_ -ne 'healthy' }).Count -ne 0) {
            Write-Warning '基础服务未全部恢复健康；仍将尝试重启原有业务容器。'
        }
        $remaining = @($running | Where-Object {
            $name = (& docker inspect $_ --format '{{.Name}}').TrimStart('/')
            $name -notin $infrastructure
        })
        if ($remaining.Count) {
            & docker start @remaining | Out-Null
            if ($LASTEXITCODE -ne 0) { Write-Warning '部分业务容器未能重启，请检查 docker compose ps。' }
        }
    }
}

$hashes = [ordered]@{}
foreach ($volume in $requiredVolumes) {
    $file = "$volume.tgz"
    $path = Join-Path $directory $file
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "备份文件缺失：$file" }
    $hashes[$file] = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
}
$manifest = [ordered]@{
    kind = 'stopped_volume_snapshot'
    project = $project
    captured_at_utc = [DateTime]::UtcNow.ToString('o')
    consistent_stop = $true
    running_container_ids = $running
    image_ids = $images
    config_sha256 = $configHashes
    volume_archive_sha256 = $hashes
    excluded = @('OCR cached models and images', 'host secret files', 'bind-mounted logs', 'local model weights', 'remote databases')
    restore_note = 'Only restore to empty volumes with matching image/config versions after verifying all hashes; never overwrite running volumes.'
}
$manifest | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $directory 'manifest.json') -Encoding utf8
Write-Output "备份完成：$directory"
