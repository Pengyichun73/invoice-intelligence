# 仅运维侧使用当前托管Hub；不读取云Token、不把MCP加入应用依赖。
$InvoiceProjectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$InvoicePublicRoot = Join-Path $InvoiceProjectRoot '.data/invited-public'

function Get-InvoiceHubUri {
    $inside = $false
    $address = $null
    foreach ($line in Get-Content -LiteralPath (Join-Path $env:USERPROFILE '.codex/config.toml') -Encoding utf8) {
        if ($line.Trim() -eq '[mcp_servers.magpie]') { $inside = $true; continue }
        if ($inside -and $line.Trim().StartsWith('[')) { break }
        if ($inside -and $line -match '^\s*url\s*=\s*["'']([^"'']+)["'']') { $address = $Matches[1] }
    }
    $uri = $null
    if (-not [uri]::TryCreate($address, [UriKind]::Absolute, [ref]$uri) -or
        -not $uri.IsLoopback -or $uri.Scheme -notin @('http', 'https') -or $uri.UserInfo) {
        throw '当前配置中没有可验证的本机Magpie Hub，未使用历史地址。'
    }
    return $uri
}

function Invoke-InvoiceHub([string]$Method, [hashtable]$Parameters) {
    $identity = [guid]::NewGuid().ToString('N')
    $body = @{ jsonrpc = '2.0'; id = $identity; method = $Method; params = $Parameters } | ConvertTo-Json -Depth 100 -Compress
    $response = Invoke-WebRequest -Uri (Get-InvoiceHubUri) -Method Post -Headers @{
        Accept = 'application/json, text/event-stream'
    } -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body)) -TimeoutSec 90
    $text = $response.Content.Trim()
    $message = $null
    if ($text.StartsWith('{')) { $message = $text | ConvertFrom-Json -Depth 100 }
    else {
        foreach ($line in $text -split '\r?\n') {
            if ($line.StartsWith('data:')) {
                $candidate = $line.Substring(5).Trim() | ConvertFrom-Json -Depth 100
                if ($candidate.id -eq $identity) { $message = $candidate; break }
            }
        }
    }
    if (-not $message -or $message.error -or $message.id -ne $identity) { throw '托管Hub响应不完整或失败。' }
    return $message.result
}

function Find-InvoiceManagedTool([string]$Suffix) {
    $tools = Invoke-InvoiceHub 'tools/list' @{}
    $names = @($tools.tools | Where-Object { $_.name.EndsWith("__$Suffix") -or $_.name -eq $Suffix })
    if ($names.Count -ne 1) { throw "未发现唯一的项目所需托管操作：$Suffix" }
    return $names[0].name
}

function Invoke-InvoiceManagedTool([string]$Name, [hashtable]$Arguments) {
    $result = Invoke-InvoiceHub 'tools/call' @{ name = $Name; arguments = $Arguments }
    for ($depth = 0; $depth -lt 8; $depth++) {
        if ($result.isError -or $result.error) { throw "托管操作失败：$Name；未使用缓存连接。" }
        if (-not $result.content) { return $result }
        $text = (@($result.content | Where-Object type -eq 'text' | ForEach-Object text) -join "`n").Trim()
        if (-not ($text.StartsWith('{') -or $text.StartsWith('['))) { throw "托管操作未返回JSON：$Name" }
        $result = $text | ConvertFrom-Json -Depth 100
    }
    throw '托管响应层级超出上限。'
}

function Save-InvoicePrivateText([string]$Path, [string]$Content) {
    $target = [IO.Path]::GetFullPath($Path)
    if (-not $target.StartsWith($InvoicePublicRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw '私有运行文件必须留在本项目.data/invited-public内。'
    }
    New-Item -ItemType Directory -Force -Path ([IO.Path]::GetDirectoryName($target)) | Out-Null
    $temporary = $target + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    try {
        [IO.File]::WriteAllText($temporary, $Content, [Text.UTF8Encoding]::new($false))
        [IO.File]::Move($temporary, $target, $true)
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary }
    }
}
