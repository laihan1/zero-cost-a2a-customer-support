$ErrorActionPreference = 'Stop'
$d = $PSScriptRoot
$root = 'C:\A2A-Benchmark'
if ($d -notmatch '^C:\\A2A-Benchmark\\trusted\\phase-4-2-[0-9a-f]{32}$') {
    throw 'Authority script must run from the candidate protected deployment.'
}
$id = 'acl-runtime-' + [guid]::NewGuid().ToString('N')
$a = "$root\protected\$id-authority.json"
$r = "$root\raw\$id-runner.json"
$t = "$root\raw\$id-token.txt"
$name = "$env:COMPUTERNAME\a2a_runner"
if ([Security.Principal.WindowsIdentity]::GetCurrent().Name -ine "$env:COMPUTERNAME\zhenhan") { throw 'Run as zhenhan.' }
& "$d\python.exe" -I -B "$d\verify_runtime.py" $a
if ($LASTEXITCODE -ne 0) { throw 'Authority path probe failed.' }
$before = Get-Content -LiteralPath $a -Raw | ConvertFrom-Json
$helper = "$d\verify-runtime-runner.ps1"
$paths = @($before.input + $before.dll + @($PSCommandPath,$helper) | Sort-Object -Unique)
function RuntimeSnapshot {
    foreach ($path in $paths) {
        $acl = Get-Acl -LiteralPath $path
        [pscustomobject]@{
            Path = $path; Owner = $acl.Owner; Sddl = $acl.Sddl
            Hash = if (Test-Path -LiteralPath $path -PathType Leaf) {
                (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
            }
        }
    }
}
$baseline = @(RuntimeSnapshot)
$baseline | Export-Clixml -LiteralPath "$root\protected\$id-before.clixml"
if (-not ('OfflineRuntimeExit' -as [type])) {
    Add-Type -TypeDefinition @"
using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class OfflineRuntimeExit {
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetExitCodeProcess(SafeProcessHandle process, out uint status);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint WaitForSingleObject(SafeProcessHandle process, uint milliseconds);
    public static uint WaitAndRead(SafeProcessHandle process, uint milliseconds) {
        if (process == null || process.IsInvalid || process.IsClosed)
            throw new System.InvalidOperationException("Invalid native Runner process handle.");
        uint wait = WaitForSingleObject(process, milliseconds);
        if (wait == 258) throw new System.TimeoutException("Runner process wait timed out.");
        if (wait == 0xffffffff) throw new Win32Exception(Marshal.GetLastWin32Error());
        if (wait != 0) throw new System.InvalidOperationException("Unexpected Runner process wait status.");
        uint status;
        if (!GetExitCodeProcess(process, out status)) throw new Win32Exception(Marshal.GetLastWin32Error());
        return status;
    }
}
"@
}
$credential = Get-Credential -UserName $name -Message 'Enter the a2a_runner password'
if (-not $credential -or $credential.UserName -ine $name) { throw 'Runner credentials required.' }
$ready = "$root\raw\$id-ready.txt"
$release = "$root\raw\$id-release.txt"
$arguments = '-NoProfile -NonInteractive -Command "& ([ScriptBlock]::Create((Get-Content -Raw -LiteralPath ''{0}''))) ''{1}'' ''{2}''"' -f $helper,$id,$d
$start = New-Object Diagnostics.ProcessStartInfo
$start.FileName = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$start.Arguments = $arguments
$start.WorkingDirectory = 'C:\'
$start.UseShellExecute = $false
$start.RedirectStandardOutput = $true
$start.RedirectStandardError = $true
$start.CreateNoWindow = $false
$start.Domain = $env:COMPUTERNAME
$start.UserName = 'a2a_runner'
$start.LoadUserProfile = $false
$commandChars = $start.FileName.Length + 3 + $start.Arguments.Length
if ($commandChars -ge 1024) { throw "Cross-account command length $commandChars exceeds the supported limit: $id" }
if (-not [IO.File]::Exists($start.FileName) -or -not [IO.Directory]::Exists($start.WorkingDirectory)) {
    throw "Cross-account executable or working directory is missing: $id"
}
$start.EnvironmentVariables.Clear()
$start.EnvironmentVariables['SystemRoot'] = $env:SystemRoot
$start.EnvironmentVariables['WINDIR'] = $env:SystemRoot
$start.EnvironmentVariables['PATH'] = "$env:SystemRoot\System32"
$start.EnvironmentVariables['PATHEXT'] = '.EXE'
$start.Password = $credential.Password
$child = $null
try {
    try { $child = [Diagnostics.Process]::Start($start) }
    catch {
        $cause = $_.Exception
        while ($null -ne $cause -and $cause -isnot [ComponentModel.Win32Exception]) {
            $cause = $cause.InnerException
        }
        if ($null -eq $cause) { throw }
        $code = $cause.NativeErrorCode
        [pscustomobject]@{ evidence = $id; native_error_code = $code; command_chars = $commandChars;
                           executable = $start.FileName; working_directory = $start.WorkingDirectory;
                           use_shell_execute = $start.UseShellExecute } |
            ConvertTo-Json | Set-Content -LiteralPath "$root\protected\$id-launch-failure.json" -Encoding UTF8
        throw "Runner process creation failed (NativeErrorCode $code, command length $commandChars): $id"
    }
    finally {
        $start.Password = $null
        $credential = $null
    }
    if ($null -eq $child) { throw "Runner process creation returned no process: $id" }
    $stdout = $child.StandardOutput.ReadToEndAsync()
    $stderr = $child.StandardError.ReadToEndAsync()
    $handle = $child.SafeHandle
    if ($null -eq $handle -or $handle.IsInvalid -or $handle.IsClosed) {
        throw "Runner process creation did not return a usable native handle: $id"
    }
    $timer = [Diagnostics.Stopwatch]::StartNew()
    while (-not [IO.File]::Exists($ready)) {
        if ($child.HasExited -or $timer.Elapsed.TotalSeconds -ge 15) {
            throw "Runner did not reach its PID handshake: $id"
        }
        Start-Sleep -Milliseconds 100
    }
    if ([IO.File]::ReadAllText($ready).Trim() -ne [string]$child.Id) {
        throw "Runner handshake PID mismatch: $id"
    }
    [IO.File]::WriteAllText($release, 'release')
    $status = [OfflineRuntimeExit]::WaitAndRead($handle, 60000)
    $stdout.GetAwaiter().GetResult() | Set-Content -LiteralPath "$root\protected\$id-runner-stdout.txt" -Encoding UTF8
    $stderr.GetAwaiter().GetResult() | Set-Content -LiteralPath "$root\protected\$id-runner-stderr.txt" -Encoding UTF8
    Write-Host "Runner evidence: $id (native exit $status)"
} finally {
    if ($null -ne $child) { $child.Dispose() }
}
if ($status -ne 0 -or -not (Test-Path -LiteralPath $r)) {
    throw "Runner path probe failed (exit $status): $id"
}
$token = Get-Content -LiteralPath $t -Raw
if ($token -notmatch [regex]::Escape($name) -or $token -match '\bS-1-5-32-544\b') { throw 'Incorrect Runner token.' }
$after = Get-Content -LiteralPath $r -Raw | ConvertFrom-Json
if (-not $after.runner_checked -or (Compare-Object $before.input $after.input)) { throw 'Runner inputs differ from Authority.' }
if (Compare-Object $before.dll $after.dll) { throw 'Runner native modules differ from Authority.' }
$final = @(RuntimeSnapshot)
$final | Export-Clixml -LiteralPath "$root\protected\$id-after.clixml"
if (Compare-Object $baseline $final -Property Path,Owner,Sddl,Hash) {
    throw 'Deployed inputs, owners or ACLs changed during the probe.'
}
"PASS deployed runtime input paths and Runner rights. Evidence: $id"
