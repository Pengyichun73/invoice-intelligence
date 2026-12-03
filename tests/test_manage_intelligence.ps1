$ErrorActionPreference = 'Stop'
$scriptPath = Join-Path $PSScriptRoot '..\scripts\manage-intelligence.ps1'
$tokens = $null
$parseErrors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile(
    $scriptPath, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw 'Startup script has syntax errors.' }
$publicParameter = $ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'PublicAccess' }
if ($null -ne $publicParameter.DefaultValue) { throw 'Public access must require an explicit switch.' }
$updateParameter = $ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'UpdateServices' }
if ($updateParameter.DefaultValue.Extent.Text -notmatch 'invoice-segmentation-worker') {
    throw 'Default update must include the batch Run creator to avoid snapshot contract drift.'
}
$definition = $ast.Find({ param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
    $node.Name -eq 'Get-ManagedProcess'
}, $true)
. ([scriptblock]::Create($definition.Extent.Text))
$RunRoot = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $RunRoot | Out-Null
$pidFile = Join-Path $RunRoot 'test.pid.json'
$ticks = [datetime]::UtcNow.Ticks
function Get-Process { param($Id, $ErrorAction)
    if ($script:processMissing) { return $null }
    return [pscustomobject]@{ Id = $Id; StartTime = [datetime]::new($ticks, [DateTimeKind]::Utc) }
}
function Get-CimInstance { param($ClassName, $Filter)
    return [pscustomobject]@{ CommandLine = $script:commandLine }
}
function Write-Record([long]$Started) {
    @{ pid = 123; started_at_ticks = $Started } | ConvertTo-Json |
        Set-Content -LiteralPath $pidFile -Encoding utf8
}
try {
    $script:commandLine = 'unrelated-process'
    Write-Record ($ticks - 30000000)
    if ($null -ne (Get-ManagedProcess 'test' 'project-marker') -or
        (Test-Path -LiteralPath $pidFile)) { throw 'Reused PID was not discarded.' }
    Write-Record $ticks
    $blocked = $false
    try { Get-ManagedProcess 'test' 'project-marker' | Out-Null }
    catch { $blocked = $true }
    if (-not $blocked -or -not (Test-Path -LiteralPath $pidFile)) {
        throw 'Unverified live process must remain blocked.'
    }
    $script:commandLine = 'project-marker --serve'
    if ($null -eq (Get-ManagedProcess 'test' 'project-marker')) {
        throw 'Matching live process was not returned.'
    }
    $script:processMissing = $true
    if ($null -ne (Get-ManagedProcess 'test' 'project-marker') -or
        (Test-Path -LiteralPath $pidFile)) { throw 'Exited process record was not discarded.' }
    $buildDefinition = $ast.Find({ param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq 'Build-ApplicationImage'
    }, $true)
    . ([scriptblock]::Create($buildDefinition.Extent.Text))
    $applicationBuildServices = @('api', 'extraction-worker')
    $ApplicationBuilder = 'invoice-intelligence-application'
    $ApplicationImageLabel = 'io.invoice-intelligence.image-role=application'
    function Get-ApplicationBuilder { return [pscustomobject]@{ Driver = 'docker-container' } }
    function Get-ApplicationBuildBuilder { return $ApplicationBuilder }
    function Get-ApplicationDependencyBase { return 'invoice-intelligence-application-base:local' }
    function Complete-ApplicationBuild { $script:cleanupCount++ }
    $script:cleanupCount = 0
    $script:dockerCalls = [Collections.Generic.List[object]]::new()
    $script:apiContainerReferences = @('deployed-api-container')
    $script:deployedImages = @('deployed-api-id')
    function Invoke-Docker([string[]]$Arguments) {
        $script:dockerCalls.Add($Arguments)
        if (($Arguments[0..1] -join ' ') -eq 'ps -aq') { return $script:apiContainerReferences }
        if (($Arguments[0..1] -join ' ') -eq 'container inspect') { return $script:deployedImages }
        if (($Arguments[0..1] -join ' ') -eq 'image ls' -and
            $Arguments[-1] -eq 'reference=invoice-intelligence-api:latest') { return 'current-api-id' }
    }
    $LocalBge = $false
    Build-ApplicationImage @('api', 'extraction-worker', 'extraction-worker')
    if ($dockerCalls.Count -ne 5 -or
        ($dockerCalls[3] -join ' ') -ne 'image tag deployed-api-id invoice-intelligence-api:rollback' -or
        ($dockerCalls[4] -join ' ') -ne 'buildx build --builder invoice-intelligence-application --load --pull=false --label io.invoice-intelligence.image-role=application --build-arg BASE_IMAGE=invoice-intelligence-application-base:local -f Dockerfile.application-update -t invoice-intelligence-api .') {
        throw 'Default build must preserve one rollback and build only the shared API image.'
    }
    $script:dockerCalls.Clear()
    $LocalBge = $true
    Build-ApplicationImage @('api', 'extraction-worker', 'extraction-worker')
    if ($dockerCalls.Count -ne 7 -or
        ($dockerCalls[6] -join ' ') -ne 'image tag invoice-intelligence-api invoice-intelligence-extraction-worker') {
        throw 'Legacy local BGE mode must retain selected service tag compatibility.'
    }
    $script:dockerCalls.Clear()
    $LocalBge = $false
    $RebuildDependencies = $true
    $ApplicationDependencyBase = 'invoice-intelligence-application-base:local'
    Build-ApplicationImage @('api')
    if ($dockerCalls.Count -ne 6 -or $dockerCalls[4].Count -ne 13 -or
        ($dockerCalls[4] -join ' ') -ne 'buildx build --builder invoice-intelligence-application --load --pull=false --label io.invoice-intelligence.image-role=application -f Dockerfile -t invoice-intelligence-api .' -or
        ($dockerCalls[5] -join ' ') -ne 'image tag invoice-intelligence-api invoice-intelligence-application-base:local') {
        throw 'Dependency rebuild must be explicit and refresh the reusable base only after success.'
    }
    $RebuildDependencies = $false
    $dockerCalls.Clear()
    $script:deployedImages = @('deployed-api-id', 'other-api-id')
    $blocked = $false
    try { Build-ApplicationImage @('api') } catch { $blocked = $true }
    if (-not $blocked -or @($dockerCalls | Where-Object {
        ($_[0..1] -join ' ') -in @('image tag', 'buildx build')
    }).Count) { throw 'Different API container images must block rollback tagging and building.' }
    $script:apiContainerReferences = @()
    $dockerCalls.Clear()
    Build-ApplicationImage @('api')
    if (($dockerCalls[3] -join ' ') -ne 'image tag current-api-id invoice-intelligence-api:rollback') {
        throw 'Without an API container, the existing latest tag must be preserved.'
    }
    $switchDefinition = $ast.Find({ param($node)
        $node -is [Management.Automation.Language.SwitchStatementAst]
    }, $true)
    $updateClause = $switchDefinition.Clauses | Where-Object { $_.Item1.Value -eq 'update' }
    $script:composeCalls = [Collections.Generic.List[object]]::new()
    function Invoke-Compose([string[]]$Arguments) { $script:composeCalls.Add($Arguments) }
    function Start-Frontend { throw 'Frontend was not selected.' }
    $UpdateServices = @('api', 'extraction-worker')
    $Build = $true
    $IncludeFrontend = $false
    & ([scriptblock]::Create($updateClause.Item2.Extent.Text.Trim().TrimStart('{').TrimEnd('}')))
    if ($composeCalls.Count -ne 2 -or
        $cleanupCount -ne 1 -or
        ($composeCalls[0] -join ' ') -ne 'up -d --no-deps --no-build --pull never api extraction-worker') {
        throw 'Update must not start or pull unrelated dependencies.'
    }
    $UpdateServices = @()
    $blocked = $false
    try { & ([scriptblock]::Create($updateClause.Item2.Extent.Text.Trim().TrimStart('{').TrimEnd('}'))) }
    catch { $blocked = $true }
    if (-not $blocked -or $composeCalls.Count -ne 2) { throw 'Empty targets must not update the whole project.' }
    $UpdateServices = @('api')
    function Invoke-Compose([string[]]$Arguments) { throw 'Simulated deployment failure.' }
    $blocked = $false
    try { & ([scriptblock]::Create($updateClause.Item2.Extent.Text.Trim().TrimStart('{').TrimEnd('}'))) }
    catch { $blocked = $true }
    if (-not $blocked -or $cleanupCount -ne 1) { throw 'Failed deployment must preserve old images.' }
    $startClause = $switchDefinition.Clauses | Where-Object { $_.Item1.Value -eq 'start' }
    function Assert-LocalModelImages {}
    function Start-HostOcr {}
    function Invoke-Compose([string[]]$Arguments) { $script:composeCalls.Add($Arguments) }
    $Build = $false
    $IncludeFrontend = $false
    $services = @('api')
    foreach ($PublicAccess in @($false, $true)) {
        $composeCalls.Clear()
        & ([scriptblock]::Create($startClause.Item2.Extent.Text.Trim().TrimStart('{').TrimEnd('}')))
        $expectedCalls = if ($PublicAccess) { 3 } else { 2 }
        if ($composeCalls.Count -ne $expectedCalls -or
            ($composeCalls[0] -join ' ') -ne 'up -d --no-build --pull never api') {
            throw 'Startup must reuse existing images without pulling dependencies.'
        }
        if ($PublicAccess -and
            ($composeCalls[1] -join ' ') -ne 'exec -T vercel-gateway nginx -s reload') {
            throw 'Public startup must refresh gateway upstreams after container recreation.'
        }
    }
    Write-Host 'PASS: public startup reloads gateway upstreams; normal startup does not touch the gateway.'
    Write-Host 'PASS: reused PID, identity mismatch, matching process, exited process; syntax valid.'
    Write-Host 'PASS: single build, targeted tags, no dependency startup/pull, empty-target protection.'
} finally {
    if (Test-Path -LiteralPath $pidFile) { Remove-Item -LiteralPath $pidFile }
    Remove-Item -LiteralPath $RunRoot
}
