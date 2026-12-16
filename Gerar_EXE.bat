@echo off
cd /d "%~dp0"
title Gerar EXE - Steam Save Backup

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo Python nao foi encontrado neste computador.
    echo Instale em https://www.python.org/downloads/
    echo e marque a opcao "Add Python to PATH" durante a instalacao.
    echo.
    pause
    exit /b 1
)

if not exist "steam_save_backup_gui.py" (
    echo Rode este arquivo na mesma pasta dos arquivos .py do programa.
    pause
    exit /b 1
)

echo [1/3] Instalando componentes - PyInstaller, PyYAML e Pillow...
%PY% -m pip install --quiet --upgrade pyinstaller pyyaml pillow
if errorlevel 1 (
    echo.
    echo Nao consegui instalar os componentes. Confira a internet e tente de novo.
    pause
    exit /b 1
)

echo [2/3] Gerando o programa - leva de 1 a 3 minutos...
set "ICON="
if exist "steam_save_backup.ico" set "ICON=--icon steam_save_backup.ico"
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name SteamSaveBackup %ICON% ^
    --hidden-import app_icon ^
    --hidden-import game_recognition ^
    --hidden-import yaml ^
    --hidden-import PIL._tkinter_finder ^
    --exclude-module numpy --exclude-module matplotlib --exclude-module pandas --exclude-module scipy ^
    steam_save_backup_gui.py
if errorlevel 1 (
    echo.
    echo Deu erro ao gerar o programa. Role a tela para cima para ver o motivo.
    pause
    exit /b 1
)

echo [3/3] Finalizando...
if exist "dist\SteamSaveBackup.exe" (
    copy /y "dist\SteamSaveBackup.exe" "SteamSaveBackup.exe" >nul
    rmdir /s /q build dist 2>nul
    del /q SteamSaveBackup.spec 2>nul
    echo.
    echo Pronto! O programa esta aqui:
    echo   %~dp0SteamSaveBackup.exe
    echo.
    echo Pode copiar so esse arquivo para onde quiser. A pasta "cache" e o
    echo "extra_paths.txt" serao criados ao lado dele.
    explorer /select,"%~dp0SteamSaveBackup.exe"
) else (
    echo Nao achei o .exe gerado. Veja as mensagens acima.
)
echo.
pause
