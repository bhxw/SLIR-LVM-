#Requires -Version 5.1
<#
.SYNOPSIS
  One-click build, test and acceptance pipeline for the i.MX6ULL edge terminal.

.DESCRIPTION
  Runs, in order:
    1. regenerate the offline 1-bit bitmap font (SimHei/Consolas -> Go source)
    2. go vet ./...
    3. go test ./...            (unit tests: fb / ui / touch / api)
    4. native build + preview    (4 acceptance PNGs into out\)
    5. CGO-free ARM cross build  (out\edge_linux_arm)
    6. verify artefacts (ELF e_machine=40, static, PNG sizes, tests) and write
       ..\artifacts\metrics\edge_imx6ull_build.json via tools_verify_build.py

  No hardware and no network access is performed: the board is not wired up yet,
  so this script only produces PC evidence plus the deployable ARM binary.

.PARAMETER GoExe
  Path to go.exe (defaults to the portable toolchain, falls back to PATH).

.PARAMETER Python
  Python with Pillow for font generation (defaults to trustlogic\.venv).

.PARAMETER SkipFont
  Reuse the existing font_bitmap_gen.go instead of re-rasterising.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File edge_imx6ull\build_and_test.ps1
#>
[CmdletBinding()]
param(
    [string]$GoExe = 'E:\tools\go\bin\go.exe',
    [string]$Python = 'E:\Desktop\thesis\trustlogic\.venv\Scripts\python.exe',
    [switch]$SkipFont
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
if (-not $root) { $root = (Get-Location).Path }
Push-Location $root
$failure = 0

function Step([string]$text) {
    Write-Host ''
    Write-Host "=== $text ===" -ForegroundColor Cyan
}

try {
    if (-not (Test-Path $GoExe)) {
        $cmd = Get-Command go -ErrorAction SilentlyContinue
        if ($null -eq $cmd) { throw "Go toolchain not found at $GoExe and not on PATH" }
        $GoExe = $cmd.Source
    }
    if (-not (Test-Path $Python)) { throw "Python with Pillow not found at $Python" }

    $buildDir = Join-Path $root 'out\build'
    New-Item -ItemType Directory -Force -Path $buildDir | Out-Null
    $vetLog = Join-Path $buildDir 'vet.log'
    $testLog = Join-Path $buildDir 'test.log'
    $previewLog = Join-Path $buildDir 'preview.log'
    $crossLog = Join-Path $buildDir 'cross.log'
    $fontLog = Join-Path $buildDir 'font.log'
    $metrics = Join-Path $root '..\artifacts\metrics\edge_imx6ull_build.json'

    # ---------------------------------------------------------------- font ----
    if ($SkipFont) {
        Write-Host '[1/6] font: skipped (-SkipFont)'
    } else {
        Step '[1/6] regenerate offline bitmap font (Pillow -> internal/fb/font_bitmap_gen.go)'
        & $Python (Join-Path $root 'tools_gen_font.py') 2>&1 |
            Tee-Object -FilePath $fontLog | ForEach-Object { Write-Host "  $_" }
        if ($LASTEXITCODE -ne 0) { throw "font generation failed (exit $LASTEXITCODE)" }
    }

    # ----------------------------------------------------------------- vet ----
    Step '[2/6] go vet ./...'
    $env:CGO_ENABLED = '0'
    $env:GOOS = 'windows'
    $env:GOARCH = 'amd64'
    $goVersion = (& $GoExe version) -join ' '
    Write-Host "  $goVersion"
    $vetOut = (& $GoExe vet ./... 2>&1) | Out-String
    Set-Content -Path $vetLog -Value $vetOut -Encoding utf8 -NoNewline
    if ($LASTEXITCODE -ne 0) {
        Write-Host $vetOut -ForegroundColor Red
        throw "go vet failed (exit $LASTEXITCODE)"
    }
    Write-Host '  clean'

    # ---------------------------------------------------------------- test ----
    Step '[3/6] go test ./...'
    $testOut = (& $GoExe test ./... -count=1 2>&1) | Out-String
    Set-Content -Path $testLog -Value $testOut -Encoding utf8 -NoNewline
    Write-Host $testOut
    if ($LASTEXITCODE -ne 0) { throw "go test failed (exit $LASTEXITCODE)" }

    # ------------------------------------------------------------- preview ----
    Step '[4/6] native build + PNG preview (-preview-out out)'
    $exe = Join-Path $root 'out\edge_preview.exe'
    & $GoExe build -trimpath -o $exe ./cmd/edge 2>&1 | ForEach-Object { Write-Host "  $_" }
    if ($LASTEXITCODE -ne 0) { throw "native build failed" }
    $previewOut = (& $exe -preview-out (Join-Path $root 'out') 2>&1) | Out-String
    Set-Content -Path $previewLog -Value $previewOut -Encoding utf8 -NoNewline
    Write-Host $previewOut
    if ($LASTEXITCODE -ne 0) { throw "preview render failed (exit $LASTEXITCODE)" }

    # --------------------------------------------------------- cross build ----
    Step '[5/6] cross build: CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7'
    $env:GOOS = 'linux'
    $env:GOARCH = 'arm'
    $env:GOARM = '7'
    $env:CGO_ENABLED = '0'
    $armBin = Join-Path $root 'out\edge_linux_arm'
    $crossOut = (& $GoExe build -trimpath -ldflags '-s -w -X main.BuildVersion=1.0.0-imx6ull' -o $armBin ./cmd/edge 2>&1) | Out-String
    Set-Content -Path $crossLog -Value $crossOut -Encoding utf8 -NoNewline
    if ($LASTEXITCODE -ne 0) {
        Write-Host $crossOut -ForegroundColor Red
        throw "ARM cross build failed (exit $LASTEXITCODE)"
    }
    $armItem = Get-Item $armBin
    Write-Host ("  {0}  {1:N0} bytes" -f $armItem.Name, $armItem.Length)

    # ------------------------------------------------------------- verify ----
    Step '[6/6] verify artefacts + write metrics JSON'
    & $Python (Join-Path $root 'tools_verify_build.py') `
        --bin $armBin `
        --png-dir (Join-Path $root 'out') `
        --metrics $metrics `
        --test-log $testLog `
        --vet-log $vetLog `
        --preview-log $previewLog `
        --go-version $goVersion `
        --target 'linux/arm GOARM=7 CGO_ENABLED=0'
    if ($LASTEXITCODE -ne 0) {
        $failure = 1
        Write-Host '[RESULT] verification FAILED' -ForegroundColor Red
    } else {
        Write-Host ''
        Write-Host '[RESULT] OK: vet + tests + 4 PNGs + static ARM binary verified' -ForegroundColor Green
        Write-Host "         metrics: $metrics"
    }
}
catch {
    $failure = 1
    Write-Host "[ERROR] $($_.Exception.Message)" -ForegroundColor Red
}
finally {
    Pop-Location
}
exit $failure
