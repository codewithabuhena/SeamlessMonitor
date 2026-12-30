@echo off
rem Builds dist\SeamlessMonitor.exe.
rem Keep this file in the same folder as SeamlessMonitor.pyw and SeamlessMonitor.ico.
cd /d "%~dp0"

set PROBLEM=SeamlessMonitor.pyw is not in this folder.
if not exist SeamlessMonitor.pyw goto failed
set PROBLEM=SeamlessMonitor.ico is not in this folder.
if not exist SeamlessMonitor.ico goto failed

set PROBLEM=Python was not found. Install it from python.org first.
python --version
if errorlevel 1 goto failed

set PROBLEM=PyInstaller could not be installed. Check the internet connection.
python -m pip install --upgrade pyinstaller
if errorlevel 1 goto failed

set PROBLEM=The build failed. If SeamlessMonitor is running, exit it and try again.
python -m PyInstaller --noconfirm --clean --onefile --windowed --name SeamlessMonitor --icon SeamlessMonitor.ico SeamlessMonitor.pyw
if errorlevel 1 goto failed

echo.
echo Done. Your app is dist\SeamlessMonitor.exe
explorer /select,"%~dp0dist\SeamlessMonitor.exe"
pause
exit /b 0

:failed
echo.
echo %PROBLEM%
pause
exit /b 1
