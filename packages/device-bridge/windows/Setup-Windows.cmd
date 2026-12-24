@echo off
setlocal
set "WDB_PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if exist "%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe" set "WDB_PS=%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
set "WDB_NO_PAUSE=0"
if /I "%~1"=="--no-pause" set "WDB_NO_PAUSE=1"
rem Check the token, not the optional Windows Server service used by net session.
"%WDB_PS%" -NoLogo -NoProfile -Command "$p=New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent()); if($p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){exit 0}else{exit 1}"
if errorlevel 1 goto elevate
"%WDB_PS%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Install-Bridge.ps1"
set "WDB_EXIT=%ERRORLEVEL%"
if not "%WDB_EXIT%"=="0" echo Installation failed. Keep the error above; existing Windows SSH and networking were not replaced.
if "%WDB_NO_PAUSE%"=="0" pause
exit /b %WDB_EXIT%

:elevate
set "WDB_SELF=%~f0"
"%WDB_PS%" -NoLogo -NoProfile -Command "$ErrorActionPreference='Stop'; try { if($env:WDB_NO_PAUSE -eq '1'){$child=Start-Process -FilePath $env:WDB_SELF -ArgumentList '--no-pause' -Verb RunAs -Wait -PassThru}else{$child=Start-Process -FilePath $env:WDB_SELF -Verb RunAs -Wait -PassThru}; exit $child.ExitCode } catch { Write-Error $_ -ErrorAction Continue; exit 1 }"
exit /b %ERRORLEVEL%
