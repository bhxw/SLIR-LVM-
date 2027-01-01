@echo off
set IDF_PATH=C:\Espressif\v6.0.3\esp-idf
set ESP_IDF_VERSION=6.0
set IDF_PYTHON_ENV_PATH=C:\Users\dead_fish__\.espressif\python_env\idf6.0_py3.13_env
set OPENOCD_SCRIPTS=C:\Users\dead_fish__\.espressif\tools\openocd-esp32\v0.12.0-esp32-20260703\openocd-esp32\share\openocd\scripts
set IDF_CCACHE_ENABLE=1
set ESP_ROM_ELF_DIR=C:\Users\dead_fish__\.espressif\tools\esp-rom-elfs\20260528\
set PATH=C:\Espressif\v6.0.3\esp-idf\components\espcoredump;C:\Espressif\v6.0.3\esp-idf\components\partition_table;C:\Espressif\v6.0.3\esp-idf\components\app_update;C:\Users\dead_fish__\.espressif\tools\xtensa-esp-elf-gdb\17.1_20260402\xtensa-esp-elf-gdb\bin;C:\Users\dead_fish__\.espressif\tools\xtensa-esp-elf\esp-15.2.0_20251204\xtensa-esp-elf\bin;C:\Users\dead_fish__\.espressif\tools\riscv32-esp-elf\esp-15.2.0_20251204\riscv32-esp-elf\bin;C:\Users\dead_fish__\.espressif\tools\esp32ulp-elf\2.38_20240113\esp32ulp-elf\bin;C:\Users\dead_fish__\.espressif\tools\cmake\4.0.3\bin;C:\Users\dead_fish__\.espressif\tools\openocd-esp32\v0.12.0-esp32-20260703\openocd-esp32\bin;C:\Users\dead_fish__\.espressif\tools\ninja\1.12.1\;C:\Users\dead_fish__\.espressif\tools\idf-exe\1.0.3\;C:\Users\dead_fish__\.espressif\tools\ccache\4.12.1\ccache-4.12.1-windows-x86_64;C:\Users\dead_fish__\.espressif\tools\dfu-util\0.11\dfu-util-0.11-win64;C:\Users\dead_fish__\.espressif\python_env\idf6.0_py3.13_env\Scripts;C:\Espressif\v6.0.3\esp-idf\tools;%PATH%
set IDF_DEACTIVATE_FILE_PATH=E:\Desktop\thesis\trustlogic\tmp3prazkqnidf_74500
set IDF_TOOLS_INSTALL_CMD=C:\Espressif\v6.0.3\esp-idf\install.bat
set IDF_TOOLS_EXPORT_CMD=C:\Espressif\v6.0.3\esp-idf\export.bat
set IDF_TOOLS_JSON_PATH=C:\Espressif\v6.0.3\esp-idf\tools\tools.json
set IDF_TOOLS_PY_PATH=C:\Espressif\v6.0.3\esp-idf\tools\idf_tools.py
DOSKEY idf.py=python.exe "%IDF_PATH%\tools\idf.py" $*
DOSKEY esptool.py=python.exe "%IDF_PATH%\components\esptool_py\esptool\esptool.py" $*
DOSKEY espefuse.py=python.exe "%IDF_PATH%\components\esptool_py\esptool\espefuse.py" $*
DOSKEY espsecure.py=python.exe "%IDF_PATH%\components\esptool_py\esptool\espsecure.py" $*
DOSKEY otatool.py=python.exe "%IDF_PATH%\components\app_update\otatool.py" $*
DOSKEY parttool.py=python.exe "%IDF_PATH%\components\partition_table\parttool.py" $*
echo.
echo Done! You can now compile ESP-IDF projects.
echo Go to the project directory and run:
echo.
echo   idf.py build
echo.