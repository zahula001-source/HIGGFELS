@echo off
chcp 65001 >nul
title Giai phong cong 5333 - Antidetect Tool
cd /d "%~dp0"

echo Dang kiem tra tien trinh giu cong 5333...

for /f "tokens=5" %%P in ('netstat -ano -p tcp ^| findstr /R /C:":5333 .*LISTENING"') do (
    set "PID=%%P"
)

if not defined PID (
    echo Cong 5333 dang trong. Ban co the chay tool.
    pause
    exit /b 0
)

echo Dang dong tien trinh PID %PID%...
taskkill /PID %PID% /T /F >nul 2>&1
timeout /t 2 /nobreak >nul

netstat -ano -p tcp | findstr /R /C:":5333 .*LISTENING" >nul
if errorlevel 1 (
    echo Da giai phong cong 5333 thanh cong.
) else (
    echo Khong the giai phong cong 5333. Hay mo file nay bang Run as administrator.
)

pause
