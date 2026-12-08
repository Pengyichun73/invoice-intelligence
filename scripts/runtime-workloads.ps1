# 只描述现有Worker组合，不启动服务、不读取私有配置，也不切换活动业务版本。
function Get-InvoiceApplicationUpdateArguments {
    param([bool]$KeepStopped = $false)
    if ($KeepStopped) {
        return @('up', '--no-start', '--no-deps', '--no-build', '--pull', 'never')
    }
    return @('up', '-d', '--no-deps', '--no-build', '--pull', 'never')
}

function Get-InvoiceWorkloadWorkers {
    param(
        [ValidateSet('standard', 'daily', 'governance', 'evaluation')]
        [string]$Workload = 'standard'
    )
    switch ($Workload) {
        'daily' { return @('extraction-worker', 'invoice-segmentation-worker') }
        'governance' { return @('extraction-worker', 'invoice-segmentation-worker',
            'memory-admission', 'conflict-reevaluation') }
        'evaluation' { return @('evaluation-worker') }
        'standard' { return @('extraction-worker', 'invoice-segmentation-worker',
            'memory-admission', 'conflict-reevaluation', 'transaction-analysis-worker',
            'storage-lifecycle-worker') }
    }
}
