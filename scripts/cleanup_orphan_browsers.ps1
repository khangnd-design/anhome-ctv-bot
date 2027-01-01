param(
    [Parameter(Mandatory = $true)]
    [string]$ProfileRoot
)

$ErrorActionPreference = 'Stop'
$root = [System.IO.Path]::GetFullPath($ProfileRoot).TrimEnd('\')
if (-not (Test-Path -LiteralPath $root -PathType Container)) {
    exit 0
}

try {
    $processes = Get-CimInstance Win32_Process -Filter "Name='chrome.exe' OR Name='chromium.exe' OR Name='chrome-headless-shell.exe' OR Name='msedge.exe'"
} catch {
    exit 0
}

foreach ($proc in $processes) {
    if (-not $proc.CommandLine) { continue }
    if ($proc.CommandLine.IndexOf($root, [System.StringComparison]::OrdinalIgnoreCase) -lt 0) { continue }
    if ($proc.ProcessId -eq $PID) { continue }
    try {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop
    } catch {
    }
}
exit 0
