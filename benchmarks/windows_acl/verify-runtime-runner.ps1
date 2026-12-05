param([string]$Id, [string]$RuntimePath)
$ErrorActionPreference = 'Stop'
if ($Id -notmatch '^acl-runtime-[0-9a-f]{32}$') { exit 89 }
$root = 'C:\A2A-Benchmark'
if ($RuntimePath -notmatch '^C:\\A2A-Benchmark\\trusted\\phase-4-2-[0-9a-f]{32}$') {
    throw 'Runner runtime path must be an absolute candidate directory under the protected deployment root.'
}
$runtime = $RuntimePath
foreach ($directory in @($root, "$root\trusted", $runtime)) {
    $item = Get-Item -LiteralPath $directory -Force
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Runner deployment directory is not a regular directory: $directory"
    }
}
$ready = "$root\raw\$Id-ready.txt"
$release = "$root\raw\$Id-release.txt"
[IO.File]::WriteAllText($ready, [string]$PID)
$wait = [Diagnostics.Stopwatch]::StartNew()
while (-not [IO.File]::Exists($release)) {
    if ($wait.Elapsed.TotalSeconds -ge 30) { exit 90 }
    Start-Sleep -Milliseconds 100
}
& "$env:SystemRoot\System32\whoami.exe" /all | Out-File -LiteralPath "$root\raw\$Id-token.txt"
if ($LASTEXITCODE -ne 0) { exit 91 }
& "$runtime\python.exe" -I -B "$runtime\verify_runtime.py" "$root\raw\$Id-runner.json" runner
exit $LASTEXITCODE

