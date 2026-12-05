import os
import subprocess
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "benchmarks" / "windows_acl"
RUNTIME = r"C:\A2A-Benchmark\trusted\phase-4-2-" + "a" * 32
EVIDENCE_ID = "acl-runtime-" + "b" * 32


@pytest.mark.skipif(os.name != "nt", reason="Requires Windows PowerShell")
@pytest.mark.parametrize(
    ("runtime", "reparse", "error"),
    [
        (RUNTIME, False, None),
        (r"C:\A2A-Benchmark\raw\phase-4-2-" + "a" * 32, False, "absolute candidate directory"),
        ("phase-4-2-" + "a" * 32, False, "absolute candidate directory"),
        (RUNTIME, True, "not a regular directory"),
    ],
)
def test_candidate_runtime_passed_to_fileless_script_block(tmp_path, runtime, reparse, error):
    authority = (SCRIPTS / "verify-runtime-acl.ps1").read_text(encoding="utf-8-sig")
    arguments = next(line for line in authority.splitlines() if line.startswith("$arguments = "))
    template, values = arguments.removeprefix("$arguments = ").rsplit(" -f ", 1)
    assert values == "$helper,$id,$d"
    runner = (SCRIPTS / "verify-runtime-runner.ps1").read_text(encoding="utf-8-sig")
    # Exercise the real prologue and argument binding without doing an ACL probe.
    prologue, _ = runner.split('$ready =', 1)
    attributes = "ReparsePoint" if reparse else "Directory"
    mock = (
        "function Get-Item { param([string]$LiteralPath, [switch]$Force) "
        f"[pscustomobject]@{{PSIsContainer=$true; Attributes=[IO.FileAttributes]::{attributes}}} }}\n"
    )
    prologue = prologue.replace("$ErrorActionPreference = 'Stop'\n", "$ErrorActionPreference = 'Stop'\n" + mock)
    helper = tmp_path / "Runner helper.ps1"
    helper.write_text(prologue + 'if ($PSScriptRoot) { throw "Unexpected script path" }\n$runtime\n', encoding="utf-8")
    args = template[1:-1].replace("''", "'").format(str(helper).replace("'", "''"), EVIDENCE_ID, runtime)
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = f'{subprocess.list2cmdline([str(executable)])} {args}'
    result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    if error is None:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == RUNTIME
    else:
        assert result.returncode != 0
        assert error in result.stderr
