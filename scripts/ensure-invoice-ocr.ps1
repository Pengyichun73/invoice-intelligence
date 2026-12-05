[CmdletBinding()]
param(
    [ValidateSet('auto', 'gpu', 'cpu')][string]$Device = 'auto',
    [switch]$Build
)

$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$cpuImage = 'invoice-intelligence-ocr:local'
$gpuImage = 'invoice-intelligence-ocr:gpu'
$baseArgs = @('compose', '--env-file', '.env.compose', '-f', 'compose.ocr.yml')

function Start-OcrContainer([string]$SelectedDevice, [bool]$Rebuild = $false) {
    $composeArgs = $baseArgs
    $image = $gpuImage
    if ($SelectedDevice -eq 'cpu') {
        $composeArgs += @('-f', 'compose.ocr-cpu.yml')
        $image = $cpuImage
    } else {
        $composeArgs += @('-f', 'compose.ocr-gpu.yml')
    }
    $composeArgs += @('--profile', 'ocr')
    $imageId = & docker image ls --quiet $image
    if ($LASTEXITCODE -ne 0) { throw '无法读取本机 OCR 镜像。' }
    if ($Rebuild -or !$imageId) {
        $runtimeImage = if ($SelectedDevice -eq 'cpu') {
            'invoice-intelligence-ocr-runtime:cpu'
        } else { 'invoice-intelligence-ocr-runtime:gpu' }
        & docker image inspect $runtimeImage --format '{{.Id}}' 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "离线OCR底座不存在：$runtimeImage；未自动下载依赖。" }
        & docker @composeArgs build --pull=false ocr | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "$SelectedDevice OCR 镜像构建失败。" }
    }
    & docker @composeArgs up -d --no-build --no-deps ocr | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "$SelectedDevice OCR 容器启动失败。" }
    $deadline = [DateTime]::UtcNow.AddSeconds(180)
    while ([DateTime]::UtcNow -lt $deadline) {
        $details = & docker @composeArgs ps --all --format json ocr
        if ($LASTEXITCODE -ne 0) { throw '无法读取 OCR 容器状态。' }
        if ($details) {
            $container = @($details | ConvertFrom-Json)[0]
            if ($container.Health -eq 'healthy') { return }
            if ($container.State -in @('exited', 'dead') -or $container.Health -eq 'unhealthy') {
                throw "$SelectedDevice OCR 未正常就绪，请查看容器日志。"
            }
        }
        Start-Sleep -Seconds 2
    }
    throw "$SelectedDevice OCR 等待就绪超时。"
}

Push-Location $projectRoot
try {
    $resolvedCompose = & docker @baseArgs --profile ocr config --format json
    if ($LASTEXITCODE -ne 0) { throw '无法解析OCR配置，未启动容器。' }
    $resolvedOcr = ($resolvedCompose | ConvertFrom-Json).services.ocr
    $modelMount = @($resolvedOcr.volumes | Where-Object { $_.target -eq '/models' })
    if ($modelMount.Count -ne 1 -or -not $modelMount[0].read_only) {
        throw 'OCR需要唯一的只读模型目录，未启动容器。'
    }
    $modelRoot = $modelMount[0].source
    foreach ($model in @('PP-OCRv6_small_det', 'PP-OCRv6_small_rec')) {
        if (-not (Test-Path -LiteralPath (Join-Path $modelRoot "$model/inference.yml") -PathType Leaf)) {
            throw "OCR模型目录不完整：$model。启动不会下载模型。"
        }
    }
    $network = 'invoice-intelligence_default'
    $networkId = @(& docker network inspect $network --format '{{.Id}}' 2>$null)
    if ($LASTEXITCODE -ne 0 -or $networkId.Count -ne 1) {
        throw '发票 Compose 网络尚未建立；先启动业务服务，再启动可选 OCR。'
    }
    $cpuImageId = & docker image ls --quiet $cpuImage
    if ($LASTEXITCODE -ne 0) { throw '无法读取 OCR 基础镜像。' }
    $selected = $Device
    if ($Device -eq 'auto') {
        $gpuAvailable = $false
        try {
            $probeImage = if ($cpuImageId) { $cpuImage } else { 'invoice-intelligence-ocr-runtime:cpu' }
            & docker run --rm --pull never --network none --gpus all --entrypoint nvidia-smi $probeImage -L 2>$null | Out-Null
            $gpuAvailable = $LASTEXITCODE -eq 0
        } catch {}
        $selected = if ($gpuAvailable) { 'gpu' } else { 'cpu' }
        if (!$gpuAvailable) { Write-Warning 'Docker GPU 不可用，当前启动回退到 CPU OCR。' }
    }
    try {
        Start-OcrContainer -SelectedDevice $selected -Rebuild:$Build
    } catch {
        if ($Device -ne 'auto' -or $selected -ne 'gpu') { throw }
        $diagnostics = Join-Path $projectRoot '.data/logs'
        New-Item -ItemType Directory -Force -Path $diagnostics | Out-Null
        $failurePath = Join-Path $diagnostics ('invoice-ocr-gpu-' + [Guid]::NewGuid().ToString('N') + '.log')
        $_.Exception.Message | Out-File -LiteralPath $failurePath -Encoding utf8
        Write-Warning 'GPU OCR 未就绪，诊断已保留；本次切换到 CPU，OCR 保持可选辅助来源。'
        $selected = 'cpu'
        Start-OcrContainer -SelectedDevice $selected -Rebuild:$Build
    }
    Write-Host "OCR 已就绪：$selected"
    Write-Output $selected
} finally {
    Pop-Location
}
