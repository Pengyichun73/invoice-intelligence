"""只执行纯组合／拒绝分支，不调用Docker、云端或业务服务。"""

import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def powershell(code):
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", code],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_scripts_parse_without_executing_them():
    paths = [
        "scripts/runtime-workloads.ps1",
        "scripts/manage-intelligence.ps1",
        "scripts/Start-InvitedPublicAccess.ps1",
        "scripts/backup-intelligence-state.ps1",
    ]
    for path in paths:
        output = powershell(
            "$tokens=$null; $issues=$null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{path}', "
            "[ref]$tokens,[ref]$issues); @($issues | ForEach-Object Message) | ConvertTo-Json"
        )
        assert output in {"", "[]"}, (path, output)


def test_workload_combinations_only_return_existing_workers():
    output = powershell(
        ". ./scripts/runtime-workloads.ps1; $sets=@{}; "
        "foreach($kind in @('standard','daily','governance','evaluation')) "
        "{$sets[$kind]=@(Get-InvoiceWorkloadWorkers -Workload $kind)}; "
        "$sets | ConvertTo-Json -Compress"
    )
    combinations = json.loads(output)
    assert combinations["daily"] == ["extraction-worker", "invoice-segmentation-worker"]
    assert combinations["governance"] == [
        *combinations["daily"],
        "memory-admission",
        "conflict-reevaluation",
    ]
    assert combinations["evaluation"] == ["evaluation-worker"]
    assert len(combinations["standard"]) == len(set(combinations["standard"])) == 6


def test_application_update_can_recreate_without_starting_consumers():
    output = powershell(
        ". ./scripts/runtime-workloads.ps1; "
        "@{ stopped=@(Get-InvoiceApplicationUpdateArguments -KeepStopped $true); "
        "normal=@(Get-InvoiceApplicationUpdateArguments) } | ConvertTo-Json -Compress"
    )
    options = json.loads(output)
    assert options["stopped"] == ["up", "--no-start", "--no-deps", "--no-build", "--pull", "never"]
    assert options["normal"] == ["up", "-d", "--no-deps", "--no-build", "--pull", "never"]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ("-Action start-workers", "WorkerServices"),
        ("-Action stop-workers -WorkerServices memory-admission", "ComposeFile"),
        (
            "-Action start-workers -ComposeFile compose.local.yml "
            "-WorkerServices memory-admission -Build",
            "cannot build",
        ),
        ("-Action stop -Workload daily", "only supported"),
        ("-Action start -KeepStopped", "only supported"),
    ],
)
def test_invalid_worker_commands_stop_before_docker(arguments, expected):
    output = powershell(
        "function global:docker { throw 'UNEXPECTED_DOCKER_CALL' }; "
        f"try {{ & ./scripts/manage-intelligence.ps1 {arguments}; exit 2 }} "
        "catch { Write-Output $_.Exception.Message }"
    )
    assert "UNEXPECTED_DOCKER_CALL" not in output
    assert expected in output
