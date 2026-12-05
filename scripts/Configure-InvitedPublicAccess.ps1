param([ValidateSet('Resources','Frontend','Turnstile','Worker','Security','Activate')][string]$Stage = 'Resources')
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$python = Join-Path $root '.venv/Scripts/python.exe'
$entry = @{ Resources = 'configure.py'; Frontend = 'frontend.py'; Turnstile = 'configure_turnstile.py'; Worker = 'publish.py'; Security = 'harden.py'; Activate = 'activate.py' }[$Stage]
& $python (Join-Path $PSScriptRoot "public-access/$entry")
if ($LASTEXITCODE -ne 0) { throw '发票受邀配置未完成；核对私有检查点后恢复，不重复创建资源。' }
