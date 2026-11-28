@echo off
setlocal
if not exist "%~dp0HiggsfieldPortable.exe" (
    echo Hay giai nen toan bo file ZIP truoc khi chay.
    pause
    exit /b 1
)
start "" "%~dp0HiggsfieldPortable.exe"
