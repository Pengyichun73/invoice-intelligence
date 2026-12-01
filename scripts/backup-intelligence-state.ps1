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
foreach ($volume in $requiredVolumes) {
    $null = & docker volume inspect $volume 2>$null
    if ($LASTEXITCODE -ne 0) { throw "缺少卷：$volume" }
}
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
            'run', '--rm',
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
        foreach ($name in $infrastructure) {
            & docker start $name | Out-Null
            if ($LASTEXITCODE -ne 0) { Write-Warning "未能重启 $name" }
        }
        $deadline = (Get-Date).AddMinutes(3)
        while ((Get-Date) -lt $deadline) {
            $health = @($infrastructure | ForEach-Object {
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
    excluded = @('host OCR model/process', 'host secret files', 'bind-mounted logs', 'local model weights')
    restore_note = 'Only restore to empty volumes with matching image/config versions after verifying all hashes; never overwrite running volumes.'
}
$manifest | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $directory 'manifest.json') -Encoding utf8
Write-Output "备份完成：$directory"
