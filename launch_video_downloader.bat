@echo off
setlocal
cd /d "%~dp0"

where pyw >nul 2>nul
if %errorlevel% equ 0 (
    start "" pyw -3 "%~dp0main.py"
    exit /b 0
)

where pythonw >nul 2>nul
if %errorlevel% equ 0 (
    start "" pythonw "%~dp0main.py"
    exit /b 0
)

echo 找不到 Python 圖形介面啟動程式，改用主控台啟動以顯示錯誤。
py -3 "%~dp0main.py"
pause
