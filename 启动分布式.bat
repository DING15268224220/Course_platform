@echo off
setlocal
cd /d "%~dp0"
docker compose version || goto fail
docker info >nul || goto fail
python tools\cluster_env.py || goto fail
docker compose up -d --build || goto fail
for /f "tokens=2 delims==" %%P in ('findstr /B "COURSE_PORT=" .env') do start "" "http://127.0.0.1:%%P"
exit /b 0
:fail
echo Check Docker Desktop, Docker Compose and Python, then retry.
pause
exit /b 1
