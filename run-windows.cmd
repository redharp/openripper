@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Install Python 3.12+, then run: py -m venv .venv
  echo Then run: .venv\Scripts\python.exe -m pip install -e ".[dev]"
  exit /b 1
)
if not exist "data" mkdir "data"
set "OPENRIPPER_SIMULATE=false"
set "OPENRIPPER_UDEV_DISCOVERY=false"
if not defined OPENRIPPER_ENGINE_COMMAND if exist "%~dp0build\uvrip\uvrip.exe" (
  set "OPENRIPPER_ENGINE_COMMAND=%~dp0build\uvrip\uvrip.exe"
)
if not defined OPENRIPPER_LIBRARY_ROOT set "OPENRIPPER_LIBRARY_ROOT=%~dp0library"
if not defined OPENRIPPER_DATABASE_URL (
  rem Keep existing history when an installation predates the app rename.
  rem Opening the legacy database in place avoids moving a live SQLite file.
  if exist "data\openripper.db" (
    set "OPENRIPPER_DATABASE_URL=sqlite:///%~dp0data\openripper.db"
  ) else if exist "data\disc-goblin.db" (
    set "OPENRIPPER_DATABASE_URL=sqlite:///%~dp0data\disc-goblin.db"
  ) else (
    set "OPENRIPPER_DATABASE_URL=sqlite:///%~dp0data\openripper.db"
  )
)
if not defined OPENRIPPER_POLL_INTERVAL set "OPENRIPPER_POLL_INTERVAL=5"
echo Starting OpenRipper. Open http://localhost:8080 and choose Settings to set the destination.
.venv\Scripts\python.exe -m openripper.main
