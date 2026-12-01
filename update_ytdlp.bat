@echo off
chcp 65001 >nul
echo ==== Update yt-dlp (run this when downloads start failing) ====
python -m pip install --upgrade yt-dlp
pause
