<#
.SYNOPSIS
Streams Windows resource samples as UTF-8 JSON Lines to the owning monitor.
.DESCRIPTION
ConfigPath must contain the externally verified monitoring_id, adapter_id,
adapter_instance, monotonic anchor, Ollama listener port, approved child_names,
and counters (cpu_percent, available_ram, dedicated_vram, optional shared_gpu).
Counter values are exact local PowerShell paths such as those returned by
Get-Counter -ListSet. The supplier verifies their semantics, units, and the
adapter instance mapping. This script has no model or calibration controls.
#>
[CmdletBinding()]
param(
    [string] $ConfigPath
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-LocalCounterPath([string] $Path) {
    if ($Path -match '^\\\\([^\\]+)(\\.+)$') {
        if ($Matches[1] -ne '.' -and $Matches[1] -ne $env:COMPUTERNAME) {
            throw 'Only local counters are supported.'
        }
        $Path = $Matches[2]
    }
    if ($Path -notmatch '^\\[^\\]+\\[^\\]+$' -or $Path -match '[*?\[\]]') {
        throw 'An exact local counter path is required.'
    }
    return $Path
}

function Get-CounterPaths($Config) {
    $paths = [ordered]@{}
    foreach ($name in @('cpu_percent', 'available_ram', 'dedicated_vram', 'shared_gpu')) {
        $property = $Config.counters.PSObject.Properties[$name]
        if ($null -eq $property -or -not $property.Value) {
            if ($name -ne 'shared_gpu') { throw "Missing required counter mapping $name." }
            continue
        }
        $path = Get-LocalCounterPath $property.Value
        if ($path -in $paths.Values) { throw 'Counter mappings must be distinct.' }
        if ($name -in @('dedicated_vram', 'shared_gpu')) {
            $instanceSuffix = [regex]::Escape('(' + $Config.adapter_instance + ')')
            if ($path -notmatch ('^\\[^\\]+{0}\\[^\\]+$' -f $instanceSuffix)) {
                throw 'GPU counter paths must explicitly name the verified adapter instance.'
            }
        }
        $paths[$name] = $path
    }
    return $paths
}

function Get-MonotonicSeconds {
    return [Diagnostics.Stopwatch]::GetTimestamp() / [double][Diagnostics.Stopwatch]::Frequency
}

function New-ResourceQuery {
    if (-not ('FormalResourceQuery' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public sealed class FormalResourceQuery : IDisposable
{
    private IntPtr query;

    [StructLayout(LayoutKind.Sequential)]
    private struct FormattedValue
    {
        public uint Status;
        public double Value;
    }

    [DllImport("pdh.dll", CharSet = CharSet.Unicode)]
    private static extern uint PdhOpenQuery(string source, IntPtr userData, out IntPtr queryHandle);
    [DllImport("pdh.dll", CharSet = CharSet.Unicode)]
    private static extern uint PdhAddCounter(IntPtr queryHandle, string path, IntPtr userData, out IntPtr counter);
    [DllImport("pdh.dll")]
    private static extern uint PdhCollectQueryData(IntPtr queryHandle);
    [DllImport("pdh.dll")]
    private static extern uint PdhGetFormattedCounterValue(IntPtr counter, uint format, IntPtr type, out FormattedValue value);
    [DllImport("pdh.dll")]
    private static extern uint PdhCloseQuery(IntPtr queryHandle);

    public FormalResourceQuery()
    {
        uint status = PdhOpenQuery(null, IntPtr.Zero, out query);
        if (status != 0) throw new InvalidOperationException("PdhOpenQuery failed: 0x" + status.ToString("X8"));
    }

    public IntPtr Add(string path)
    {
        IntPtr counter;
        uint status = PdhAddCounter(query, path, IntPtr.Zero, out counter);
        if (status != 0) throw new InvalidOperationException("PdhAddCounter failed: 0x" + status.ToString("X8"));
        return counter;
    }

    public uint Collect() { return PdhCollectQueryData(query); }

    public double? Read(IntPtr counter)
    {
        const uint DoubleWithoutCap = 0x00000200 | 0x00008000;
        FormattedValue result;
        uint status = PdhGetFormattedCounterValue(counter, DoubleWithoutCap, IntPtr.Zero, out result);
        if (status != 0 || result.Status > 1 || Double.IsNaN(result.Value)
            || Double.IsInfinity(result.Value) || result.Value < 0) return null;
        return result.Value;
    }

    public void Dispose()
    {
        if (query == IntPtr.Zero) return;
        PdhCloseQuery(query);
        query = IntPtr.Zero;
    }
}
'@
    }
    return [FormalResourceQuery]::new()
}

function Convert-ByteCounter($Value) {
    if ($null -eq $Value -or $Value -ge [double][long]::MaxValue -or $Value -ne [math]::Truncate($Value)) {
        return $null
    }
    return [long] $Value
}

function Get-ProcessIdentity($Process) {
    return @{
        pid = [int] $Process.ProcessId
        started_utc = $Process.CreationDate.ToUniversalTime().ToString('o')
        parent_pid = [int] $Process.ParentProcessId
    }
}

function Get-ProcessSample {
    $result = @{
        server = $null; server_status = 'unavailable'
        child = $null; child_status = 'unavailable'
        working_set = $null; private_bytes = $null
    }
    try {
        # Query all listeners to distinguish an absent port from an inspection error.
        $listeners = @(Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq $config.port)
        $owners = @($listeners | Select-Object -ExpandProperty OwningProcess -Unique)
        if ($owners.Count -eq 0) {
            $result.server_status = 'absent'
            return $result
        }
        if ($owners.Count -ne 1) {
            $result.server_status = 'ambiguous'
            return $result
        }
        $serverPid = [int] $owners[0]
        $server = Get-CimInstance Win32_Process -Filter "ProcessId = $serverPid"
        if ($null -eq $server) {
            $result.server_status = 'absent'
            return $result
        }
        $result.server = Get-ProcessIdentity $server
        $result.server_status = 'ok'
        $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $serverPid" |
            Where-Object Name -In $config.child_names)
        if ($children.Count -eq 0) {
            $result.child_status = 'absent'
            return $result
        }
        if ($children.Count -ne 1) {
            $result.child_status = 'ambiguous'
            return $result
        }
        $child = $children[0]
        $formalChild = $config.PSObject.Properties['formal_child_executable']
        if ($null -ne $formalChild -and (
            $child.ExecutablePath -ine $formalChild.Value -or
            $child.ParentProcessId -ne $serverPid -or
            $child.CreationDate -lt $server.CreationDate
        )) {
            return $result
        }
        $result.child = Get-ProcessIdentity $child
        $result.child_status = 'ok'
        $memory = Get-Process -Id $result.child.pid
        try {
            # CIM timestamps have microsecond precision. Reject a reused PID.
            $startDifference = [math]::Abs(
                $memory.StartTime.ToUniversalTime().Ticks - $child.CreationDate.ToUniversalTime().Ticks
            )
            if ($startDifference -ge 10 -or $memory.HasExited -or
                ($null -ne $formalChild -and $memory.Path -ine $formalChild.Value)) {
                $result.child = $null
                $result.child_status = 'unavailable'
                return $result
            }
            $result.working_set = [long] $memory.WorkingSet64
            $result.private_bytes = [long] $memory.PrivateMemorySize64
        } finally {
            $memory.Dispose()
        }
    } catch {
        # Preserve successful fields and explicit unavailability for failed inspection.
    }
    return $result
}

# The clock and wait callbacks keep the slot scheduler testable without counters.
function Invoke-SamplingSchedule([double] $Anchor, [scriptblock] $Clock, [scriptblock] $Wait,
                                 [scriptblock] $Capture, [scriptblock] $Miss, [scriptblock] $Supplement) {
    for ($slot = [long]0; ; $slot++) {
        $start = $Anchor + $slot
        $end = $start + 1
        $now = & $Clock
        while ($now -lt $start) {
            & $Wait ($start - $now)
            $now = & $Clock
        }
        if ($now -ge $end) {
            & $Miss $slot 'slot_elapsed_before_collection' $now
            continue
        }
        & $Capture $slot $end
        if ($null -ne $Supplement) {
            $midpoint = $start + 0.5
            $now = & $Clock
            while ($now -lt $midpoint) {
                & $Wait ($midpoint - $now)
                $now = & $Clock
            }
            if ($now -lt $end) { & $Supplement $slot $end }
        }
    }
}

function Invoke-ResourceSampler($Config, [scriptblock] $Clock = ${function:Get-MonotonicSeconds},
                                [scriptblock] $Wait = { param($Seconds) Start-Sleep -Milliseconds ([int][math]::Ceiling($Seconds * 1000)) }) {
    if (-not $Config.monitoring_id -or -not $Config.adapter_id -or -not $Config.adapter_instance) {
        throw 'Verified monitoring and adapter identifiers are required.'
    }
    if ($Config.anchor -lt 0 -or $Config.port -lt 1 -or $Config.port -gt 65535 -or
        @($Config.child_names).Count -eq 0) {
        throw 'Invalid sampler clock or process discovery configuration.'
    }
    foreach ($name in $Config.child_names) {
        if ($name -notmatch '^[a-zA-Z0-9_-]+\.exe$') {
            throw 'Inference process names must be exact executable names.'
        }
    }
    if (-not [Diagnostics.Stopwatch]::IsHighResolution) {
        throw 'The sampler requires a high-resolution Windows performance counter clock.'
    }
    $paths = Get-CounterPaths $Config
    $query = New-ResourceQuery
    $supplementQuery = $null
    try {
        $handles = @{}
        foreach ($name in $paths.Keys) {
            try {
                $handles[$name] = $query.Add($paths[$name])
            } catch {
                if ($name -ne 'shared_gpu') { throw }
            }
        }
        # Prime the persistent query before the first scheduled slot.
        $counterState = @{ Primed = ($query.Collect() -eq 0) }
        $supplement = $null
        if ($Config.PSObject.Properties['supplemental'] -and $Config.supplemental -eq $true) {
            # A separate PDH query keeps the formal CPU counter interval intact.
            $supplementQuery = New-ResourceQuery
            $extra = @{}
            foreach ($name in @('cpu_percent', 'available_ram', 'dedicated_vram')) {
                $extra[$name] = $supplementQuery.Add($paths[$name])
            }
            $extraState = @{ Primed = ($supplementQuery.Collect() -eq 0) }
            $supplement = {
                param($Slot, $Deadline)
                $started = & $Clock
                if ($started -ge $Deadline) { return }
                $status = $supplementQuery.Collect()
                $values = @{}
                if ($status -eq 0 -and $extraState.Primed) {
                    $values.cpu_percent = $supplementQuery.Read($extra.cpu_percent)
                    $values.available_ram = Convert-ByteCounter ($supplementQuery.Read($extra.available_ram))
                    $values.dedicated_vram = Convert-ByteCounter ($supplementQuery.Read($extra.dedicated_vram))
                }
                $extraState.Primed = ($status -eq 0)
                $acquired = & $Clock
                if ($acquired -ge $Deadline) { return }
                $payload = @{
                    kind = 'diagnostic_supplement'; monitoring_id = $Config.monitoring_id
                    adapter_id = $Config.adapter_id; slot = $Slot; values = $values
                    counter_started_monotonic = $started; monotonic = $acquired
                    utc = [DateTimeOffset]::UtcNow.ToString('o')
                } | ConvertTo-Json -Compress
                $sent = (& $Clock).ToString('R', [Globalization.CultureInfo]::InvariantCulture)
                [Console]::WriteLine($payload.Substring(0, $payload.Length - 1) +
                    ',"serialization_finished_monotonic":' + $sent + '}')
            }
        }
        $miss = {
            param($Slot, $Reason, $Observed)
            $diagnostic = @{
                monitoring_id = $Config.monitoring_id; slot = $Slot
                reason = $Reason; observed_monotonic = $Observed
            }
            [Console]::Error.WriteLine(($diagnostic | ConvertTo-Json -Compress))
        }
        Invoke-SamplingSchedule $Config.anchor $Clock $Wait {
            param($Slot, $Deadline)
            $collectionStarted = & $Clock
            if ($collectionStarted -ge $Deadline) {
                & $miss $Slot 'slot_elapsed_before_collection' $collectionStarted
                return
            }
            $status = $query.Collect()
            $dedicated = $null
            $ram = $null
            $cpu = $null
            $shared = $null
            if ($status -eq 0) {
                $dedicated = Convert-ByteCounter ($query.Read($handles.dedicated_vram))
                $ram = Convert-ByteCounter ($query.Read($handles.available_ram))
                if ($counterState.Primed) { $cpu = $query.Read($handles.cpu_percent) }
                if ($handles.ContainsKey('shared_gpu')) {
                    $shared = Convert-ByteCounter ($query.Read($handles.shared_gpu))
                }
            }
            $counterState.Primed = ($status -eq 0)
            $acquired = & $Clock
            if ($acquired -ge $Deadline) {
                & $miss $Slot 'counter_collection_overran_slot' $acquired
                return
            }
            $utc = [DateTimeOffset]::UtcNow.ToString('o')
            $processStarted = & $Clock
            $process = Get-ProcessSample
            $processFinished = & $Clock
            $adapter = $null
            if ($null -ne $dedicated) { $adapter = $Config.adapter_id }
            $sharedReason = $null
            if ($null -eq $shared) { $sharedReason = 'counter_unavailable' }
            $record = @{
                monitoring_id = $Config.monitoring_id
                slot = $Slot; monotonic = $acquired; utc = $utc
                adapter_id = $adapter
                server = $process.server; server_status = $process.server_status
                child = $process.child; child_status = $process.child_status
                values = @{
                    dedicated_vram = $dedicated; available_ram = $ram; cpu_percent = $cpu
                    working_set = $process.working_set; private_bytes = $process.private_bytes
                }
                optional = @{
                    shared_gpu = @{ value = $shared; reason = $sharedReason }
                    shared_capacity = @{ value = $null; reason = 'attribution_unverified' }
                    gpu_engine = @{ value = $null; reason = 'attribution_unverified' }
                    gpu_temperature = @{ value = $null; reason = 'counter_unavailable' }
                    model_load_ms = @{ value = $null; reason = 'attribution_unverified' }
                }
                counter_started_monotonic = $collectionStarted
                process_started_monotonic = $processStarted
                process_finished_monotonic = $processFinished
            }
            $record.serialization_started_monotonic = & $Clock
            $payload = $record | ConvertTo-Json -Depth 5 -Compress
            $serialized = (& $Clock).ToString('R', [Globalization.CultureInfo]::InvariantCulture)
            # Append the serialization end time without serializing the payload twice.
            [Console]::WriteLine($payload.Substring(0, $payload.Length - 1) +
                ',"serialization_finished_monotonic":' + $serialized + '}')
        } $miss $supplement
    } finally {
        if ($null -ne $supplementQuery) { $supplementQuery.Dispose() }
        $query.Dispose()
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    if (-not $ConfigPath) { throw 'ConfigPath is required.' }
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $ownedConfig = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($ownedConfig.PSObject.Properties['stop_path']) {
        try {
            Invoke-ResourceSampler $ownedConfig -Clock {
                if ([IO.File]::Exists($ownedConfig.stop_path)) {
                    throw 'Authority-owned sampler stop requested'
                }
                Get-MonotonicSeconds
            }
        } catch {
            if ($_.Exception.Message -ne 'Authority-owned sampler stop requested') { throw }
        }
    } else {
        Invoke-ResourceSampler $ownedConfig
    }
}

