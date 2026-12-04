param()
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Invoice-Cloud.ps1')

function Set-InvoiceSshIdentity([object]$Binding) {
    if ($Binding.project -ne 'invoice-intelligence' -or $Binding.instanceId -notmatch '^i-[a-zA-Z0-9]+$') { throw '不接受其他项目的SSH绑定。' }
    $trustedFile = Join-Path $InvoiceProjectRoot 'secrets/invoice_storage_known_hosts'
    $keyFile = Join-Path $InvoiceProjectRoot 'secrets/invoice_storage_ed25519'
    if (-not (Test-Path -LiteralPath $trustedFile) -or -not (Test-Path -LiteralPath $keyFile)) { throw '缺少发票项目既有可信主机或受限密钥。' }
    if ($Binding.trustedKnownHost -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw '缺少原可信主机记录索引。' }
    $records = @(& ssh-keygen -F $Binding.trustedKnownHost -f $trustedFile)
    if ($LASTEXITCODE -ne 0) { throw '既有可信文件中没有原主机公钥，未扫描或自动信任新主机。' }
    $alias = 'invoice-intelligence-' + $Binding.instanceId
    $lines = @($records | Where-Object { $_ -and -not $_.StartsWith('#') } | ForEach-Object {
        $fields = $_ -split '\s+'
        if ($fields.Count -lt 3 -or $fields[0].StartsWith('@')) { throw '可信主机记录格式不支持自动映射。' }
        "$alias $($fields[1]) $($fields[2])"
    }) | Sort-Object -Unique
    if (-not $lines.Count) { throw '没有已保存的可信SSH公钥。' }
    $destination = Join-Path $InvoicePublicRoot 'known_hosts'
    $text = ($lines -join "`n") + "`n"
    if (Test-Path -LiteralPath $destination) {
        if ((Get-Content -LiteralPath $destination -Raw -Encoding utf8) -ne $text) { throw '原可信公钥与项目别名记录不一致，必须人工核实。' }
    } else { Save-InvoicePrivateText $destination $text }
    $Binding | Add-Member -NotePropertyName hostKeyAlias -NotePropertyValue $alias -Force
    $Binding | Add-Member -NotePropertyName knownHostsFile -NotePropertyValue $destination -Force
    $Binding | Add-Member -NotePropertyName identityFile -NotePropertyValue $keyFile -Force
    return $Binding
}

if ($MyInvocation.InvocationName -ne '.') {
    $path = Join-Path $InvoicePublicRoot 'connection.json'
    $binding = Get-Content -LiteralPath $path -Raw -Encoding utf8 | ConvertFrom-Json
    $binding = Set-InvoiceSshIdentity $binding
    Save-InvoicePrivateText $path ($binding | ConvertTo-Json -Depth 20)
    [pscustomobject]@{ hostKeyAlias = $binding.hostKeyAlias; knownHostsFile = $binding.knownHostsFile }
}
