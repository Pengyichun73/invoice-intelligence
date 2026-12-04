$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '../Invoice-Cloud.ps1')

if (-not ('InvoicePublicAccess.NativeArguments' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace InvoicePublicAccess {
    public static class NativeArguments {
        [DllImport("shell32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern IntPtr CommandLineToArgvW(string commandLine, out int count);
        [DllImport("kernel32.dll")]
        private static extern IntPtr LocalFree(IntPtr memory);
        public static string[] Parse(string commandLine) {
            int count;
            IntPtr memory = CommandLineToArgvW(commandLine, out count);
            if (memory == IntPtr.Zero) throw new System.ComponentModel.Win32Exception();
            try {
                var result = new string[count];
                for (int i = 0; i < count; i++)
                    result[i] = Marshal.PtrToStringUni(Marshal.ReadIntPtr(memory, i * IntPtr.Size));
                return result;
            } finally { LocalFree(memory); }
        }
    }
}
'@
}

function Test-InvoiceProcessArguments([string]$CommandLine, [string[]]$Markers) {
    if (-not $CommandLine -or -not $Markers.Count) { return $false }
    $tokens = [InvoicePublicAccess.NativeArguments]::Parse($CommandLine)
    for ($i = 0; $i -lt $Markers.Count; $i++) {
        $marker = $Markers[$i]
        if ($marker.StartsWith('--') -and $i + 1 -lt $Markers.Count -and -not $Markers[$i + 1].StartsWith('--')) {
            $value = $Markers[++$i]
            $positions = @(for ($j = 1; $j -lt $tokens.Count; $j++) { if ($tokens[$j] -ceq $marker) { $j } })
            if ($positions.Count -ne 1 -or $positions[0] + 1 -ge $tokens.Count -or $tokens[$positions[0] + 1] -cne $value) { return $false }
        } elseif (@($tokens | Select-Object -Skip 1 | Where-Object { $_ -ceq $marker }).Count -ne 1) {
            return $false
        }
    }
    return $true
}

function Get-InvoiceOwnedProcess([string]$Executable, [string[]]$Markers) {
    $name = [IO.Path]::GetFileName($Executable)
    $owned = @(Get-CimInstance Win32_Process -Filter "Name='$name'" | Where-Object {
        if (-not $_.ExecutablePath -or $_.ExecutablePath -ne $Executable -or -not $_.CommandLine) { return $false }
        return Test-InvoiceProcessArguments $_.CommandLine $Markers
    })
    if ($owned.Count -gt 1) { throw '存在多个相同项目进程，未猜测PID。' }
    return $owned
}

function Stop-InvoiceOwnedProcess([string]$Executable, [string[]]$Markers) {
    $owned = @(Get-InvoiceOwnedProcess $Executable $Markers)
    foreach ($process in $owned) {
        $fresh = Get-CimInstance Win32_Process -Filter "ProcessId=$($process.ProcessId)" -ErrorAction SilentlyContinue
        if (-not $fresh) { continue }
        if ($fresh.CreationDate -ne $process.CreationDate -or $fresh.ExecutablePath -ne $Executable) { throw '进程身份已变化，未停止。' }
        if (-not (Test-InvoiceProcessArguments $fresh.CommandLine $Markers)) { throw '进程参数已变化，未停止。' }
        Stop-Process -Id $fresh.ProcessId
        Wait-Process -Id $fresh.ProcessId -Timeout 15 -ErrorAction SilentlyContinue
    }
    if (@(Get-InvoiceOwnedProcess $Executable $Markers).Count) { throw '不能确认项目进程已停止。' }
}

function Start-InvoiceOwnedProcess([string]$Name, [string]$Executable, [string[]]$Arguments, [string[]]$Markers) {
    $record = Join-Path $InvoicePublicRoot "$Name.pid.json"
    if (Test-Path -LiteralPath $record) {
        $saved = Get-Content -LiteralPath $record -Raw | ConvertFrom-Json
        $existing = Get-CimInstance Win32_Process -Filter "ProcessId=$($saved.pid)" -ErrorAction SilentlyContinue
        if ($existing -and ($existing.ExecutablePath -ne $Executable -or
            -not (Test-InvoiceProcessArguments $existing.CommandLine $Markers))) { throw 'PID被其他进程使用，未启动重复进程。' }
    }
    $matches = @(Get-InvoiceOwnedProcess $Executable $Markers)
    if ($matches.Count) { return [pscustomobject]@{ id = $matches[0].ProcessId; created = $false } }
    $argumentsText = ($Arguments | ForEach-Object { '"' + $_.Replace('"', '\"') + '"' }) -join ' '
    $process = Start-Process -FilePath $Executable -ArgumentList $argumentsText -WorkingDirectory $InvoiceProjectRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $InvoicePublicRoot "$Name.stdout.log") -RedirectStandardError (Join-Path $InvoicePublicRoot "$Name.stderr.log")
    Save-InvoicePrivateText $record (@{ pid = $process.Id; executable = $Executable; markers = $Markers; started = $process.StartTime.ToUniversalTime().ToString('o') } | ConvertTo-Json -Depth 10)
    return [pscustomobject]@{ id = $process.Id; created = $true }
}

function Wait-InvoiceOwnedProcessReady([string]$Executable, [string[]]$Markers, [string]$Uri, [int]$Seconds, [string]$Protocol = 'http2') {
    # 有限次自恢复：本机到Cloudflare边缘的7844可能间歇超时，连接器会退出。
    # 只重启本项目自己的进程，不引入常驻轮询、计划任务或开机启动。
    $deadline = [DateTime]::UtcNow.AddSeconds($Seconds)
    $attempt = 0
    while ([DateTime]::UtcNow -lt $deadline) {
        $attempt++
        $owned = @(Get-InvoiceOwnedProcess $Executable $Markers)
        if (-not $owned.Count) {
            Write-Output "连接器未在运行，第${attempt}次按项目参数恢复。"
            Start-InvoiceOwnedProcess 'cloudflared' $Executable @('tunnel','--no-autoupdate','--protocol',$Protocol,'--metrics','127.0.0.1:18861','run','--token-file',(Join-Path $InvoicePublicRoot 'tunnel-token.txt')) $Markers | Out-Null
        }
        try {
            $response = Invoke-WebRequest $Uri -TimeoutSec 5 -UseBasicParsing
            if ($response.StatusCode -eq 200) { return $owned.Count -gt 0 ? $owned[0].ProcessId : $null }
        } catch { }
        Start-Sleep -Seconds 3
    }
    throw '连接器在规定时间内未就绪。'
}
