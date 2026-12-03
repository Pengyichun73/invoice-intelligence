$ErrorActionPreference = 'Stop'
$scriptPath = Join-Path $PSScriptRoot '..\scripts\manage-intelligence.ps1'
$tokens = $null
$parseErrors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw 'Startup script has syntax errors.' }
foreach ($name in @('Get-ApplicationBuilder', 'Test-ApplicationImageExists', 'Clear-ApplicationArtifacts')) {
    $definition = $ast.Find({ param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $true)
    . ([scriptblock]::Create($definition.Extent.Text))
}
$ApplicationBuilder = 'invoice-intelligence-application'
$ApplicationImageLabel = 'io.invoice-intelligence.image-role=application'
$applicationBuildServices = @('api', 'extraction-worker')
$PreviousApplicationImages = @('legacy-dangling')
$script:calls = [Collections.Generic.List[object]]::new()
$script:builderDriver = 'docker-container'
$script:builderPresent = $true
$script:builderStatus = 'running'
$script:context = 'desktop-linux'
function Test-ApplicationImageExists([string]$ImageId) {
    return $ImageId -ne 'deleted-digest'
}
function Invoke-Docker([string[]]$Arguments) {
    $script:calls.Add($Arguments)
    switch ($Arguments[0..1] -join ' ') {
        'ps -aq' { return @('running', 'stopped') }
        'container inspect' { return "image-$($Arguments[-1])" }
        'image ls' { return @('obsolete', 'local-digest', 'image-running', 'image-stopped', 'gpu', 'current', 'foreign', 'digest', 'obsolete') }
        'image inspect' {
            $tags = switch ($Arguments[-1]) {
                'gpu' { @('invoice-intelligence-local-bge-embedding:latest') }
                'current' { @('invoice-intelligence-api:latest') }
                'foreign' { @('unrelated-api:latest') }
                default { @() }
            }
            return ConvertTo-Json -Compress -InputObject @{
                RepoTags = @($tags)
                RepoDigests = @(
                    if ($Arguments[-1] -eq 'digest') { 'protected@sha256:abc' }
                    if ($Arguments[-1] -eq 'local-digest') { 'invoice-intelligence-api@sha256:abc' }
                )
            }
        }
        'buildx ls' {
            if ($script:builderPresent) {
                return @(
                    (ConvertTo-Json -Compress -InputObject @{ Name = $ApplicationBuilder; Driver = $script:builderDriver;
                        Nodes = @(@{ Status = $script:builderStatus }) }),
                    (ConvertTo-Json -Compress -InputObject @{ Name = $script:context; Driver = 'docker';
                        Nodes = @(@{ Status = 'running' }) })
                )
            }
            return ConvertTo-Json -Compress -InputObject @{ Name = $script:context; Driver = 'docker';
                Nodes = @(@{ Status = 'running' }) }
        }
        'context show' { return $script:context }
        'image rm' { }
        'buildx prune' { }
        default { throw "Unexpected Docker operation: $($Arguments -join ' ')" }
    }
}
$PreviousApplicationImages = @('legacy-dangling', 'deleted-digest')
Clear-ApplicationArtifacts
$removed = @($calls | Where-Object { $_[0] -eq 'image' -and $_[1] -eq 'rm' } | ForEach-Object { $_[-1] })
if (($removed -join ',') -ne 'legacy-dangling,obsolete,local-digest') {
    throw 'Cleanup must preserve GPU, tagged, digested and running/stopped container images.'
}
if (@($calls | Where-Object { $_[0] -eq 'image' -and $_[1] -eq 'inspect' -and $_[-1] -eq 'deleted-digest' }).Count) {
    throw 'Cleanup must skip image inspection for a digest already removed by Docker.'
}
$prunes = @($calls | Where-Object { $_[0] -eq 'buildx' -and $_[1] -eq 'prune' })
if ($prunes.Count -ne 2 -or
    ($prunes[0] -join ' ') -ne 'buildx prune --builder invoice-intelligence-application --force --filter type!=exec.cachemount --max-used-space 2GB' -or
    ($prunes[1] -join ' ') -ne 'buildx prune --builder desktop-linux --force --filter type!=exec.cachemount --max-used-space 2GB') {
    throw 'Cleanup must prune the dedicated application builder before the active build cache.'
}
$script:builderPresent = $false
$calls.Clear()
Clear-ApplicationArtifacts
$pruneText = (@($calls | Where-Object { $_[0] -eq 'buildx' -and $_[1] -eq 'prune' }) | ForEach-Object { $_ -join ' ' }) -join ' '
if ($pruneText -ne 'buildx prune --builder desktop-linux --force --filter type!=exec.cachemount --max-used-space 2GB') {
    throw 'Missing dedicated builder must prune only the active docker builder.'
}
$script:builderPresent = $true
$script:builderStatus = 'inactive'
$calls.Clear()
Clear-ApplicationArtifacts
$inactivePrunes = @($calls | Where-Object { $_[0] -eq 'buildx' -and $_[1] -eq 'prune' })
if ($inactivePrunes.Count -ne 1 -or ($inactivePrunes[0] -join ' ') -notmatch '--builder desktop-linux') {
    throw 'Inactive builder cleanup must not bootstrap BuildKit and must only prune the active docker builder.'
}
$script:builderDriver = 'docker'
$blocked = $false
try { Get-ApplicationBuilder | Out-Null } catch { $blocked = $true }
if (-not $blocked) { throw 'Unexpected builder driver must block cache cleanup.' }
Write-Host 'PASS: scoped cleanup; GPU, current images, stopped containers, digests, pip cache and global builders protected.'
