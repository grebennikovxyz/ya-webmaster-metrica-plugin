@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"
set "default_ui="
if "%~1"=="" set "default_ui=--desktop"
if exist ".venv\Scripts\python.exe" if exist "src\site_desk\wizard.py" goto checkout
where uv.exe >nul 2>&1
if errorlevel 1 goto missing
if exist "pyproject.toml" goto project
for %%F in ("wheels\grebennikov_ya_webmaster-*.whl") do if exist "%%~fF" (
  uv tool run --python 3.13 --from "./wheels/%%~nxF" ya-webmaster connect %default_ui% %*
  goto result
)
echo Extract the entire Ya-Webmaster ZIP before opening connect.cmd.
goto failed
:checkout
".venv\Scripts\python.exe" -I -m site_desk.cli connect %default_ui% %*
goto result
:project
uv run --python 3.13 python -m site_desk.cli connect %default_ui% %*
goto result
:missing
echo Install uv from https://docs.astral.sh/uv/getting-started/installation/ and reopen this file.
:failed
pause
exit /b 1
:result
if errorlevel 1 goto failed
