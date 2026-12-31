# PLDHE local development launcher (Windows PowerShell).
# Save this file in the project root, next to the backend folder.
# It never writes the database password to disk.

$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$apiPort = 8001

if (-not (Test-Path -LiteralPath (Join-Path $projectRoot 'backend\04_main.py') -PathType Leaf)) {
    throw 'Place start_backend.ps1 in the PLDHE_Saraiki_AI_Agent project root.'
}
if (-not (Test-Path -LiteralPath (Join-Path $projectRoot 'backend\03_database_connection.py') -PathType Leaf)) {
    throw 'The database connection test file is missing from backend.'
}

$listener = Get-NetTCPConnection -LocalPort $apiPort -State Listen -ErrorAction SilentlyContinue
if ($listener) {
    $processIds = ($listener | Select-Object -ExpandProperty OwningProcess -Unique) -join ', '
    throw "Port $apiPort is already in use (PID: $processIds). Stop the old PLDHE server with Ctrl+C if it is yours, then try again."
}

$null = Get-Command python -ErrorAction Stop
Push-Location -LiteralPath $projectRoot

try {
    $env:PLDHE_DB_HOST = '127.0.0.1'
    $env:PLDHE_DB_PORT = '5432'
    $env:PLDHE_DB_NAME = 'pldhe_db'
    $env:PLDHE_DB_USER = 'pldhe_app'

    $securePassword = Read-Host 'Enter pldhe_app database password' -AsSecureString
    $env:PLDHE_DB_PASSWORD = [System.Net.NetworkCredential]::new('', $securePassword).Password
    if ([string]::IsNullOrEmpty($env:PLDHE_DB_PASSWORD)) {
        throw 'Database password cannot be empty.'
    }

    Write-Host 'Testing PostgreSQL connection...'
    & python '.\backend\03_database_connection.py'
    if ($LASTEXITCODE -ne 0) {
        throw 'Database connection check failed. FastAPI was not started.'
    }

    Write-Host "Starting PLDHE FastAPI at http://127.0.0.1:$apiPort/docs"
    Write-Host 'Keep this window open. Press Ctrl+C to stop the development server.'
    & python -m uvicorn 'backend.04_main:app' --host 127.0.0.1 --port $apiPort --reload
    if ($LASTEXITCODE -ne 0) {
        throw "FastAPI exited with code $LASTEXITCODE."
    }
}
finally {
    Remove-Item Env:PLDHE_DB_PASSWORD -ErrorAction SilentlyContinue
    if ($null -ne $securePassword) {
        $securePassword.Dispose()
    }
    Pop-Location
}
