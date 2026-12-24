param([switch]$Initialize, [switch]$Check)
$ErrorActionPreference = 'Stop'
if ($Initialize -and $Check) { throw 'Choose either Initialize or Check.' }
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Run install.ps1 first.' }
if (-not $env:ANYDOOR_DATABASE_URL) {
    $database = Join-Path $PSScriptRoot 'data\catalog.db'
    $env:ANYDOOR_DATABASE_URL = 'sqlite+aiosqlite:///' + $database.Replace('\','/')
}
Push-Location -LiteralPath (Join-Path $PSScriptRoot 'backend')
try {
    if ($Initialize) { & $python -m app.serve --init }
    elseif ($Check) { & $python -m app.serve --check }
    else { & $python -m app.serve }
    if ($LASTEXITCODE -ne 0) { throw 'AnyDoor stopped with an error.' }
} finally { Pop-Location }
