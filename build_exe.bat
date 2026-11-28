@echo off
rem Rebuilds ShrinkZip.exe from the source (needs Python 3.8+ installed).
rem The result, ShrinkZip.exe, is placed next to this file.
rem To make the download zip for GitHub Releases afterwards: python tools\make_release.py
setlocal
cd /d "%~dp0"
if not exist ".build\venv\Scripts\python.exe" python -m venv ".build\venv" || goto :fail
".build\venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check pyinstaller inflate64 rapidgzip sv-ttk || goto :fail
rem licence texts of exactly what gets bundled
".build\venv\Scripts\python.exe" "%~dp0tools\make_notices.py" || goto :fail
".build\venv\Scripts\pyinstaller.exe" --noconfirm --onefile --windowed --name ShrinkZip ^
  --icon "%~dp0shrinkzip.ico" --version-file "%~dp0tools\version_info.txt" ^
  --add-data "%~dp0shrinkzip.ico;." --add-data "%~dp0shrinkzip.png;." ^
  --add-data "%~dp0LICENSE;." --add-data "%~dp0THIRD-PARTY-NOTICES.txt;." ^
  --collect-data sv_ttk --exclude-module PIL ^
  --distpath "%~dp0." --workpath "%~dp0.build\work" --specpath "%~dp0.build" ^
  "%~dp0shrinkzip_gui.py" || goto :fail
echo.
echo Built: %~dp0ShrinkZip.exe
exit /b 0
:fail
echo.
echo Build failed.
exit /b 1
