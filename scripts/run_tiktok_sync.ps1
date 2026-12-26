$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectDir = (Resolve-Path (Join-Path $ScriptDir "..")).Path
$LogDir = Join-Path $ProjectDir "logs"
if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

$VenvPython = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$PythonBin = if (Test-Path $VenvPython) { $VenvPython } else { "python" }

$DateStamp = Get-Date -Format "yyyy-MM-dd"
$LogFile = Join-Path $LogDir "tiktok_sync_$DateStamp.log"

Push-Location $ProjectDir
try {
    & $PythonBin (Join-Path $ProjectDir "src\tiktok_auto_sync.py") *>> $LogFile
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
