@echo off
setlocal
rem Canonical Windows entry point. The implementation remains in build.py.
set "ROOT=%~dp0"
if exist "%ROOT%.venv\Scripts\python.exe" goto repository_python
where python >nul 2>nul
if %errorlevel% equ 0 goto system_python
where py >nul 2>nul
if %errorlevel% equ 0 goto python_launcher
echo AlgoRover requires Python 3. Install Python 3 or create .venv in the repository.>&2
exit /b 127

:repository_python
"%ROOT%.venv\Scripts\python.exe" "%ROOT%build.py" %*
exit /b %errorlevel%

:system_python
python "%ROOT%build.py" %*
exit /b %errorlevel%

:python_launcher
py -3 "%ROOT%build.py" %*
exit /b %errorlevel%
