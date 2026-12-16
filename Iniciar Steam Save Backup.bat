@echo off
cd /d "%~dp0"

set "PY="
set "PYW="
where py >nul 2>nul && (set "PY=py -3" & set "PYW=pyw -3")
if not defined PY (
    where python >nul 2>nul && (set "PY=python" & set "PYW=pythonw")
)

if not defined PY (
    echo Python nao foi encontrado neste computador.
    echo Instale em https://www.python.org/downloads/
    echo e marque a opcao "Add Python to PATH" durante a instalacao.
    echo.
    pause
    exit /b
)

rem PyYAML = base de jogos reconhecidos / Pillow = capas dos jogos
%PY% -c "import yaml, PIL" >nul 2>nul
if errorlevel 1 (
    echo Instalando componentes necessarios - PyYAML e Pillow...
    %PY% -m pip install --quiet pyyaml pillow
)

start "" %PYW% "steam_save_backup_gui.py"
