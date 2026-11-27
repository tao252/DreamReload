@echo off
setlocal
REM DreamReload v1.0.0 build script: PyInstaller onedir, no console window.
REM Requires vendor\ffmpeg.exe, otherwise the packaged app has no decoder.
REM To pin an interpreter: set DR_PY=D:\Python\python.exe before running.

if not exist "vendor\ffmpeg.exe" (
    echo [X] vendor\ffmpeg.exe not found.
    echo     Put ffmpeg static build ^(win64^) into vendor\ first. See README.md.
    exit /b 1
)

set "PY=%DR_PY%"
if not defined PY if exist "%LOCALAPPDATA%\Python\bin\python.exe" set "PY=%LOCALAPPDATA%\Python\bin\python.exe"
if not defined PY set "PY=python"

"%PY%" -c "import sys, PyInstaller" 2>nul
if errorlevel 1 (
    echo [i] Installing PyInstaller...
    "%PY%" -m pip install --upgrade pyinstaller || exit /b 1
)

REM tkinterdnd2 needs its tkdnd binaries; bundle them only if installed.
set "DND="
"%PY%" -c "import tkinterdnd2" 2>nul && set "DND=--collect-all tkinterdnd2"

"%PY%" -m PyInstaller --noconfirm --clean --noconsole --onedir ^
  --name DreamReload ^
  --add-binary "vendor\ffmpeg.exe;vendor" ^
  --hidden-import pystray._win32 ^
  --hidden-import PIL._tkinter_finder ^
  %DND% ^
  main.py
if errorlevel 1 (
    echo [X] PyInstaller failed.
    exit /b 1
)

REM Keep exe next to vendor\ and config.ini: that folder is the portable package.
if not exist "dist\DreamReload\vendor" mkdir "dist\DreamReload\vendor"
copy /y "vendor\ffmpeg.exe" "dist\DreamReload\vendor\" >nul
if exist "vendor\ffprobe.exe" copy /y "vendor\ffprobe.exe" "dist\DreamReload\vendor\" >nul
copy /y "config.ini" "dist\DreamReload\" >nul 2>nul

echo [OK] Done: dist\DreamReload\DreamReload.exe
endlocal
