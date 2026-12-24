$ErrorActionPreference = 'Stop'
$venv = Join-Path $PSScriptRoot '.venv'
& py -3.13 -m venv "$venv"
if ($LASTEXITCODE -ne 0) { throw 'Python 3.13 is required.' }
$python = Join-Path $venv 'Scripts\python.exe'
& $python -m pip --isolated install --disable-pip-version-check --no-index --require-hashes --only-binary=:all: --find-links (Join-Path $PSScriptRoot 'wheels') -r (Join-Path $PSScriptRoot 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Offline installation failed.' }
