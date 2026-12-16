@echo off
setlocal EnableExtensions
title Instalador - Steam Save Backup

set "SRC=%~dp0"
set "APP=%LOCALAPPDATA%\SteamSaveBackup"
set "PYURL=https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe"
set "PYTEST=import sys,tkinter;sys.exit(0 if sys.version_info>=(3,8) else 1)"

echo ==================================================
echo   Steam Save Backup - instalador
echo ==================================================
echo.

rem ---- confere se os arquivos do programa estao ao lado deste instalador
set "FALTA="
for %%F in (steam_save_backup_gui.py steam_save_backup.py game_recognition.py) do if not exist "%SRC%%%F" set "FALTA=%%F"
if defined FALTA goto :faltando

rem ---- 1. Python
echo [1/5] Procurando o Python...
call :findpy
if defined PY goto :temPython
echo       Python nao encontrado neste computador. Instalando...
call :instalarPython
call :findpy
if not defined PY goto :semPython
:temPython
echo       OK.

rem ---- 2. bibliotecas
echo [2/5] Instalando PyYAML e Pillow...
%PY% -m pip install --quiet --disable-pip-version-check pyyaml pillow
if errorlevel 1 goto :erroPip
echo       OK.

rem ---- 3. copiar o programa
echo [3/5] Copiando o programa para:
echo       %APP%
if not exist "%APP%" mkdir "%APP%"
copy /y "%SRC%steam_save_backup_gui.py" "%APP%\" >nul
copy /y "%SRC%steam_save_backup.py" "%APP%\" >nul
copy /y "%SRC%game_recognition.py" "%APP%\" >nul
if exist "%SRC%app_icon.py" copy /y "%SRC%app_icon.py" "%APP%\" >nul
if exist "%SRC%steam_save_backup.ico" copy /y "%SRC%steam_save_backup.ico" "%APP%\" >nul
if exist "%SRC%Desinstalar_Steam_Save_Backup.bat" copy /y "%SRC%Desinstalar_Steam_Save_Backup.bat" "%APP%\Desinstalar.bat" >nul
if exist "%SRC%extra_paths.txt" if not exist "%APP%\extra_paths.txt" copy "%SRC%extra_paths.txt" "%APP%\" >nul
if not exist "%APP%\steam_save_backup_gui.py" goto :erroCopia
echo       OK.

rem ---- 4. atalhos (Area de Trabalho e Menu Iniciar)
echo [4/5] Criando os atalhos...
%PY% -c "import sys;print(sys.executable)" > "%TEMP%\ssb_pyexe.txt"
set /p PYEXE=<"%TEMP%\ssb_pyexe.txt"
del "%TEMP%\ssb_pyexe.txt" >nul 2>nul
for %%I in ("%PYEXE%") do set "PYW=%%~dpIpythonw.exe"
if not exist "%PYW%" set "PYW=%PYEXE%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$q=[char]34; $s=New-Object -ComObject WScript.Shell; foreach($d in 'Desktop','Programs'){ $p=[Environment]::GetFolderPath($d); $l=$s.CreateShortcut($p+'\Steam Save Backup.lnk'); $l.TargetPath=$env:PYW; $l.Arguments=$q+$env:APP+'\steam_save_backup_gui.py'+$q; $l.WorkingDirectory=$env:APP; $l.Description='Backup de saves dos jogos da Steam'; if(Test-Path ($env:APP+'\steam_save_backup.ico')){ $l.IconLocation=$env:APP+'\steam_save_backup.ico' }; $l.Save() }; if(Test-Path ($env:APP+'\Desinstalar.bat')){ $l=$s.CreateShortcut([Environment]::GetFolderPath('Programs')+'\Desinstalar Steam Save Backup.lnk'); $l.TargetPath=$env:APP+'\Desinstalar.bat'; $l.WorkingDirectory=$env:TEMP; $l.Save() }"
if errorlevel 1 echo       Nao consegui criar os atalhos. Abra o programa por: %PYW% "%APP%\steam_save_backup_gui.py"
if not errorlevel 1 echo       OK.

rem ---- 5. base de jogos (para reconhecer onde cada jogo guarda o save)
echo [5/5] Baixando a base de jogos - uns 18 MB, pode levar 1 minuto...
%PY% -c "import os,sys; sys.path.insert(0, os.environ['APP']); import game_recognition as gr; sys.exit(0 if gr.load_db() else 1)" >nul 2>nul
if errorlevel 1 (
    echo       Nao consegui agora. Sem problema: o programa tenta de novo ao abrir.
) else (
    echo       OK.
)

echo.
echo ==================================================
echo   Instalacao concluida!
echo   Atalho "Steam Save Backup" na Area de Trabalho e no Menu Iniciar.
echo   Seus backups ficam em: %USERPROFILE%\SteamSaveBackups
echo ==================================================
echo.
choice /c SN /n /m "Abrir o programa agora? [S/N] "
if errorlevel 2 goto :fim
start "" "%PYW%" "%APP%\steam_save_backup_gui.py"
:fim
endlocal
exit /b 0


rem ======================================================================
:findpy
set "PY="
py -3 -c "%PYTEST%" >nul 2>nul && set "PY=py -3"
if defined PY exit /b 0
python -c "%PYTEST%" >nul 2>nul && set "PY=python"
if defined PY exit /b 0
rem logo depois de instalar, o PATH desta janela ainda nao tem o Python novo
for %%D in ("%LOCALAPPDATA%\Programs\Python\Python312" "%LOCALAPPDATA%\Programs\Python\Python313" "%LOCALAPPDATA%\Programs\Python\Python311" "%LOCALAPPDATA%\Programs\Python\Python310" "%ProgramFiles%\Python312" "%ProgramFiles%\Python313") do if not defined PY if exist "%%~D\python.exe" "%%~D\python.exe" -c "%PYTEST%" >nul 2>nul && set PY="%%~D\python.exe"
exit /b 0

:instalarPython
where winget >nul 2>nul
if errorlevel 1 goto :baixarPython
echo       Instalando pelo winget - pode levar alguns minutos...
winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements >nul 2>nul
call :findpy
if defined PY exit /b 0
:baixarPython
echo       Baixando o instalador do Python em python.org...
del "%TEMP%\ssb_python_setup.exe" >nul 2>nul
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -Uri $env:PYURL -OutFile ($env:TEMP+'\ssb_python_setup.exe')" >nul 2>nul
if not exist "%TEMP%\ssb_python_setup.exe" exit /b 1
echo       Instalando o Python - pode levar alguns minutos...
start /wait "" "%TEMP%\ssb_python_setup.exe" /quiet InstallAllUsers=0 PrependPath=1 Include_launcher=1 Include_tcltk=1 Include_pip=1
del "%TEMP%\ssb_python_setup.exe" >nul 2>nul
exit /b 0

rem ======================================================================
:faltando
echo Nao achei o arquivo %FALTA% ao lado deste instalador.
echo Deixe estes arquivos todos na MESMA pasta e rode de novo:
echo   Instalar_Steam_Save_Backup.bat
echo   steam_save_backup_gui.py
echo   steam_save_backup.py
echo   game_recognition.py
echo   app_icon.py e steam_save_backup.ico - opcionais, sao o icone
echo.
pause
exit /b 1

:semPython
echo.
echo Nao consegui instalar o Python sozinho. Verifique a internet e tente de novo,
echo ou instale manualmente em https://www.python.org/downloads/
echo marcando "Add Python to PATH", e rode este instalador outra vez.
echo.
pause
exit /b 1

:erroPip
echo.
echo Nao consegui instalar PyYAML e Pillow. Verifique a internet e tente de novo.
echo.
pause
exit /b 1

:erroCopia
echo.
echo Nao consegui copiar os arquivos para %APP%
echo.
pause
exit /b 1
