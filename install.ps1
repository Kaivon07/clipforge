# ClipForge Guided Installer for Windows (PowerShell)
$ErrorActionPreference = "Stop"

Set-Location -Path $PSScriptRoot
Write-Host "=== ClipForge Windows Installer ==="

$PyCmd = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $PyCmd = "py"
    $PyArgs = @("-3")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $PyCmd = "python"
    $PyArgs = @()
} else {
    Write-Error "Python 3.10+ is required. Install from https://www.python.org/downloads/ (check 'Add python.exe to PATH')."
    exit 1
}

if (-not (Test-Path ".venv")) {
    Write-Host "[1/4] Creating Python virtual environment (.venv)..."
    & $PyCmd @PyArgs -m venv .venv
}

$VenvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$VenvCli = Join-Path $PSScriptRoot ".venv\Scripts\clipforge.exe"

Write-Host "[2/4] Installing ClipForge CLI & Python dependencies..."
& $VenvPy -m pip install --upgrade pip -q
try {
    & $VenvPy -m pip install -e ".[reframe]" -q
} catch {
    Write-Host "Notice: Optional OpenCV extra failed to install; continuing with base install (wide_fit fallback)."
    & $VenvPy -m pip install -e . -q
}

Write-Host "[3/4] Checking media engine (Docker or local ffmpeg + yt-dlp + deno)..."
$HasDocker = [bool](Get-Command docker -ErrorAction SilentlyContinue)
$DockerOk = $false
if ($HasDocker) {
    docker info *> $null
    $DockerOk = ($LASTEXITCODE -eq 0)
}
if ($DockerOk) {
    Write-Host "Docker Desktop is running. Start the worker with: docker compose up -d --build"
} elseif (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue) -or -not (Get-Command deno -ErrorAction SilentlyContinue)) {
    Write-Host "Notice: Local ffmpeg (>=5.1) or deno is missing."
    Write-Host "  - Windows: winget install Gyan.FFmpeg DenoLand.Deno yt-dlp.yt-dlp"
    Write-Host "  - Or start Docker Desktop and run: docker compose up -d --build"
}

Write-Host "[4/4] Running ClipForge doctor..."
& $VenvCli doctor
