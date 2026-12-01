@echo off
chcp 65001 >nul
cd /d "%~dp0"
python --version >nul 2>&1
if errorlevel 1 (
  echo Python not found. Please install Python and check "Add to PATH".
  pause
  exit /b
)
rem Install yt-dlp into the SAME Python that will run the program
python -c "import yt_dlp" >nul 2>&1
if errorlevel 1 python -m pip install --upgrade yt-dlp
rem Find pythonw.exe next to this python.exe so both use the same packages
for /f "delims=" %%i in ('python -c "import sys,os;print(os.path.join(os.path.dirname(sys.executable),'pythonw.exe'))"') do set "PYW=%%i"
if exist "%PYW%" (
  start "" "%PYW%" yt_downloader.pyw
) else (
  start "" python yt_downloader.pyw
)
