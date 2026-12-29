@echo off
cd /d "%~dp0..\.."
docker compose -f deploy/docker/docker-compose.console.yml up --build
pause
