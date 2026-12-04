param([switch]$Full)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'public-access/processes.ps1')
$cloudflared = Join-Path $InvoicePublicRoot 'cloudflared.exe'
$tokenPath = Join-Path $InvoicePublicRoot 'tunnel-token.txt'
if (Test-Path -LiteralPath $cloudflared) {
    Stop-InvoiceOwnedProcess $cloudflared @('--token-file', $tokenPath, '--metrics', '127.0.0.1:18861')
}
if ($Full) {
    $node = (Get-Command node.exe).Source
    Stop-InvoiceOwnedProcess $node @((Join-Path $PSScriptRoot 'public-access/origin.mjs'), (Join-Path $InvoicePublicRoot 'cloud-config.json'))
    # 只停止已归属于发票Compose项目的容器，不down、不操作卷或整台ECS。
    $owned = @(docker ps -q --filter 'label=com.docker.compose.project=invoice-intelligence')
    if ($LASTEXITCODE -ne 0) { throw '无法核对项目容器，未停止。' }
    if ($owned.Count) {
        & docker stop @owned
        if ($LASTEXITCODE -ne 0) { throw '项目容器停止失败。' }
    }
    $ocr = Join-Path $InvoiceProjectRoot '.venv-ocr/Scripts/paddlex.exe'
    if (Test-Path -LiteralPath $ocr) {
        Stop-InvoiceOwnedProcess $ocr @((Join-Path $InvoiceProjectRoot 'conf/ocr/ppocrv6_small_v1.yaml'),'--port','8277')
    }
}
Write-Output $(if ($Full) { '发票公网、本机业务及通道已停止；数据保留，ECS未停机。' } else { '仅发票Tunnel已关闭；业务、数据库和ECS保持原状。' })
