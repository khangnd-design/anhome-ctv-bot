param(
    [Parameter(Mandatory = $true)]
    [string]$ProfileRoot
)

$ErrorActionPreference = 'Stop'
$root = [System.IO.Path]::GetFullPath($ProfileRoot).TrimEnd('\')
$dataRoot = Split-Path -Parent $root
if (-not (Test-Path -LiteralPath $dataRoot -PathType Container)) {
    exit 0
}

# Hold the same byte-range lock as the running Python app throughout cleanup.
# A check followed by an unlocked cleanup could kill a newly started instance.
$lockHandle = $null
try {
    $lockHandle = [System.IO.File]::Open(
        (Join-Path $dataRoot 'bot.lock'), [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::ReadWrite
    )
    $lockHandle.Lock(0, 1)
} catch [System.IO.IOException] {
    if ($null -ne $lockHandle) { $lockHandle.Dispose() }
    Write-Warning 'Browser cleanup skipped because another bot owns the profile lock.'
    exit 86
}

try {
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { exit 0 }
    try {
        $processes = Get-CimInstance Win32_Process -Filter "Name='chrome.exe' OR Name='chromium.exe' OR Name='chrome-headless-shell.exe' OR Name='msedge.exe'"
    } catch {
        Write-Warning 'Cannot inspect browser processes during cleanup.'
        exit 1
    }

    foreach ($proc in $processes) {
        if (-not $proc.CommandLine) { continue }
        if ($proc.CommandLine.IndexOf($root, [System.StringComparison]::OrdinalIgnoreCase) -lt 0) { continue }
        if ($proc.ProcessId -eq $PID) { continue }
        try {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop
        } catch {
            Write-Warning "Cannot stop orphan browser process $($proc.ProcessId)."
        }
    }
} finally {
    $lockHandle.Dispose()
}
exit 0
