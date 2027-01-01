@echo off
REM Build the TrustLogic ESP32-S3 bridge firmware (never flashes anything).
REM Usage:  build_bridge.bat          (configure if needed, then build)
REM         build_bridge.bat clean    (wipe build dir first)
setlocal

REM --- ESP-IDF v6.0.3 environment -------------------------------------------
if not defined IDF_PYTHON_ENV_PATH (
    if exist "C:\Users\dead_fish__\.espressif\python_env\idf6.0_py3.13_env" (
        set IDF_PYTHON_ENV_PATH=C:\Users\dead_fish__\.espressif\python_env\idf6.0_py3.13_env
    )
)
call "C:\Espressif\v6.0.3\esp-idf\export.bat" >nul 2>&1
if errorlevel 1 (
    echo [build_bridge] ERROR: ESP-IDF export.bat failed
    exit /b 1
)

REM Deterministic, cache-free builds for reproducibility in the thesis runs.
set CCACHE_DISABLE=1
set IDF_CCACHE_ENABLE=0

cd /d "%~dp0bridge_fw" || exit /b 1

if /I "%~1"=="clean" (
    echo [build_bridge] idf.py fullclean
    call idf.py fullclean
    if exist sdkconfig del /q sdkconfig
)

if not exist sdkconfig (
    echo [build_bridge] idf.py set-target esp32s3
    call idf.py set-target esp32s3
    if errorlevel 1 exit /b 1
)

echo [build_bridge] idf.py build
call idf.py build
if errorlevel 1 (
    echo [build_bridge] BUILD FAILED
    exit /b 1
)

if exist build\trustlogic_bridge.bin (
    echo [build_bridge] OK: build\trustlogic_bridge.bin
    for %%F in (build\trustlogic_bridge.bin) do echo [build_bridge] size=%%~zF bytes
) else (
    echo [build_bridge] ERROR: binary not found
    exit /b 1
)

exit /b 0
