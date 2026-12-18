#!/usr/bin/env pwsh
# Run the same quality gates as CI before pushing.
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot

function Invoke-Gate {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][scriptblock]$Action
    )
    Write-Host "`n==> $Name" -ForegroundColor Cyan
    & $Action
    if ($LASTEXITCODE -ne 0) {
        throw "$Name failed with exit code $LASTEXITCODE"
    }
}

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $python = "python"
}

Push-Location (Join-Path $root "backend")
try {
    Invoke-Gate "Ruff lint" { & $python -m ruff check . }
    Invoke-Gate "Ruff format check" { & $python -m ruff format --check . }
    Invoke-Gate "pytest" { & $python -m pytest }
}
finally {
    Pop-Location
}

Push-Location (Join-Path $root "frontend")
try {
    Invoke-Gate "Frontend lint, typecheck, tests and build" { npm run check }
}
finally {
    Pop-Location
}

if (Get-Command docker -ErrorAction SilentlyContinue) {
    Invoke-Gate "actionlint" {
        docker run --rm --mount "type=bind,source=$root,target=/repo" -w /repo rhysd/actionlint:latest
    }
}
else {
    Write-Host "`nDocker not found; skipped actionlint." -ForegroundColor Yellow
}

Write-Host "`nAll local gates passed." -ForegroundColor Green
