@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ==== Build BigderMediaDL.exe (1-2 min) ====
python --version >nul 2>&1
if errorlevel 1 (
  echo Python not found. Please install Python first.
  pause
  exit /b
)
echo [1/2] Installing packages...
python -m pip install --upgrade yt-dlp pyinstaller
echo [2/2] Building...
python -m PyInstaller --noconfirm --onefile --windowed --name BigderMediaDL --collect-all yt_dlp yt_downloader.pyw
if exist dist\BigderMediaDL.exe (
  copy /y dist\BigderMediaDL.exe BigderMediaDL.exe >nul
  rmdir /s /q build
  del /q BigderMediaDL.spec
  echo.
  echo Done! BigderMediaDL.exe is in this folder.
  echo Tip: put ffmpeg.exe in the same folder so others don't need to install it.
) else (
  echo Build failed. Please screenshot the error above.
)
pause
