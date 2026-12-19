@echo off
setlocal
title Jarvis Pipe — Standalone EXE Builder
cd /d "%~dp0"

echo ===================================================
echo   JARVIS PIPE — STANDALONE INSTALLER BUILDER
echo ===================================================
echo.
echo [1/1] Building JarvisPipe.exe + JarvisPipe_Setup.exe...
echo.

python "%~dp0build_installer.py"
set "BUILD_ERR=%errorlevel%"

echo.
if not "%BUILD_ERR%"=="0" (
    echo [ERROR] Build failed with exit code %BUILD_ERR%.
)
pause
exit /b %BUILD_ERR%