@echo off
setlocal
echo ===================================================
echo   YT-DLP Workstation - Local Testing Policy
echo ===================================================
echo [INFO] Blocking .git\hooks\pre-push hooks are intentionally disabled
echo        so VS Code GUI Git operations never hang.
echo [INFO] Run the full local test suite anytime via:
echo        scripts\run_tests.bat
exit /b 0
