param([switch]$StartIfStopped, [ValidateRange(10, 600)][int]$TimeoutSeconds = 300)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Invoice-Cloud.ps1')

function Test-InvoicePublicIpv4([string]$Value) {
    if ($Value -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { return $false }
    $ip = $null
    if (-not [Net.IPAddress]::TryParse($Value, [ref]$ip) -or $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork) { return $false }
    $a = $ip.GetAddressBytes()
    return -not ($a[0] -in @(0, 10, 127) -or $a[0] -ge 224 -or
        ($a[0] -eq 169 -and $a[1] -eq 254) -or ($a[0] -eq 172 -and $a[1] -ge 16 -and $a[1] -le 31) -or
        ($a[0] -eq 192 -and ($a[1] -eq 168 -or ($a[1] -eq 0 -and $a[2] -in @(0, 2)))) -or
        ($a[0] -eq 100 -and $a[1] -ge 64 -and $a[1] -le 127) -or
        ($a[0] -eq 198 -and $a[1] -in @(18, 19)) -or
        ($a[0] -eq 198 -and $a[1] -eq 51 -and $a[2] -eq 100) -or
        ($a[0] -eq 203 -and $a[1] -eq 0 -and $a[2] -eq 113))
}

function Resolve-InvoiceEcs([object]$Binding, [bool]$AllowStart, [int]$WaitSeconds) {
    if ($Binding.project -ne 'invoice-intelligence' -or $Binding.region -ne 'cn-heyuan' -or
        $Binding.instanceId -notmatch '^i-[a-zA-Z0-9]+$') { throw '连接绑定不是已核实的发票实例。' }
    $tool = Find-InvoiceManagedTool 'AlibabaCloud___CallCLI'
    $deadline = [DateTime]::UtcNow.AddSeconds($WaitSeconds)
    $requested = $false
    do {
        $query = "aliyun ecs DescribeInstances --RegionId $($Binding.region) --region $($Binding.region) --InstanceIds '[`"$($Binding.instanceId)`"]'"
        $rows = @(Invoke-InvoiceManagedTool $tool @{
            command = $query
            x_output_jmespath_filter = 'Instances.Instance[].{InstanceId:InstanceId,RegionId:RegionId,Status:Status,PublicIpAddress:PublicIpAddress,OperationLocks:OperationLocks}'
        })
        if ($rows.Count -ne 1 -or $rows[0].InstanceId -ne $Binding.instanceId -or $rows[0].RegionId -ne $Binding.region) { throw 'ECS查询没有准确返回绑定实例。' }
        $instance = $rows[0]
        if (@($instance.OperationLocks.LockReason | Where-Object { $_ }).Count) { throw 'ECS有资源锁定，未尝试启动。' }
        if ($instance.Status -eq 'Running') {
            $addresses = @($instance.PublicIpAddress.IpAddress | Where-Object { $_ })
            if ($addresses.Count -gt 1 -or ($addresses.Count -eq 1 -and -not (Test-InvoicePublicIpv4 $addresses[0]))) {
                throw 'ECS返回了异常公网IP，未采用连接缓存。'
            }
            if ($addresses.Count -eq 1 -and (Test-InvoicePublicIpv4 $addresses[0])) {
                $Binding | Add-Member -NotePropertyName serverAddress -NotePropertyValue $addresses[0] -Force
                $Binding | Add-Member -NotePropertyName resolvedAt -NotePropertyValue ([DateTime]::UtcNow.ToString('o')) -Force
                return $Binding
            }
        } elseif ($instance.Status -eq 'Stopped') {
            if (-not $AllowStart) { throw '实例已停止，仅显式项目启动可启动既有ECS。' }
            if (-not $requested) {
                $null = Invoke-InvoiceManagedTool $tool @{ command = "aliyun ecs StartInstance --InstanceId $($Binding.instanceId) --region $($Binding.region)" }
                $requested = $true
            }
        } elseif ($instance.Status -ne 'Starting') { throw "ECS状态不允许启动：$($instance.Status)" }
        Start-Sleep -Seconds 3
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'ECS运行或公网IP等待超时，未使用旧IP、未申请EIP。'
}

if ($MyInvocation.InvocationName -ne '.') {
    $path = Join-Path $InvoicePublicRoot 'connection.json'
    if (-not (Test-Path -LiteralPath $path)) { throw '缺少项目独立实例绑定；先完成环境核实和配置。' }
    $binding = Get-Content -LiteralPath $path -Raw -Encoding utf8 | ConvertFrom-Json
    $resolved = Resolve-InvoiceEcs $binding ([bool]$StartIfStopped) $TimeoutSeconds
    Save-InvoicePrivateText $path ($resolved | ConvertTo-Json -Depth 20)
    $resolved
}
