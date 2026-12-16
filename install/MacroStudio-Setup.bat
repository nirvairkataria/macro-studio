@echo off
rem  Macro Studio - install or update. Just double-click this file.
rem  Your macros (Documents\Macro Studio) and settings are never touched.
setlocal
set "REPO=nirvairkataria/macro-studio"
set "PS1=%TEMP%\MacroStudio-setup.ps1"
echo Getting the latest Macro Studio installer...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing ('https://raw.githubusercontent.com/' + $env:REPO + '/main/install/setup.ps1') -OutFile $env:PS1"
if errorlevel 1 goto offline
goto run
:offline
if exist "%~dp0setup.ps1" (
    echo Could not download it - using the copy next to this file.
    set "PS1=%~dp0setup.ps1"
    goto run
)
echo Could not download the installer. Check your internet connection and try again.
pause
exit /b 1
:run
powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%" %*
exit /b %errorlevel%
