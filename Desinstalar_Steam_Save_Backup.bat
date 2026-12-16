@echo off
cd /d "%TEMP%"
title Desinstalar - Steam Save Backup
for %%I in ("%~dp0.") do set "APP=%%~fI"

echo Isto remove o programa e os atalhos do Steam Save Backup.
echo Seus backups em %USERPROFILE%\SteamSaveBackups NAO serao apagados.
echo.
choice /c SN /n /m "Continuar? [S/N] "
if errorlevel 2 exit /b 0

powershell -NoProfile -ExecutionPolicy Bypass -Command "foreach($d in 'Desktop','Programs'){ $p=[Environment]::GetFolderPath($d); foreach($n in 'Steam Save Backup.lnk','Desinstalar Steam Save Backup.lnk'){ Remove-Item -LiteralPath ($p+'\'+$n) -ErrorAction SilentlyContinue } }" >nul 2>nul
echo Removendo o programa...
start "" /min cmd /c "ping -n 3 127.0.0.1 >nul & rmdir /s /q "%APP%""
exit
