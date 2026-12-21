@echo off
setlocal DisableDelayedExpansion
echo ===================================================
echo   YT-DLP Workstation - Local Rust Core Builder
echo ===================================================

if exist "%USERPROFILE%\.cargo\bin" set "PATH=%USERPROFILE%\.cargo\bin;%PATH%"
if exist "C:\msys64\ucrt64\bin" set "PATH=C:\msys64\ucrt64\bin;%PATH%"

where cargo >nul 2>nul
if %ERRORLEVEL% NEQ 0 (
    echo [!] Error: Rust 'cargo' was not found on PATH.
    echo     Install via: winget install Rustlang.Rustup
    exit /b 1
)

if not defined PYTHON_EXE set "PYTHON_EXE=python"
pushd "%~dp0..\rust_core" || exit /b 1
if exist dist del /q dist\ytdlp_rust_core-*.whl
echo [*] Building optimized release wheel with Maturin...
%PYTHON_EXE% -m maturin build --locked --release --out dist
if %ERRORLEVEL% NEQ 0 (
    popd
    echo [!] Rust extension build failed.
    exit /b 1
)

if not exist dist\ytdlp_rust_core-*.whl (
    popd
    exit /b 1
)
for %%f in (dist\ytdlp_rust_core-*.whl) do (
    echo [*] Installing %%f...
    %PYTHON_EXE% -m pip install --force-reinstall --no-deps "%%f"
    if errorlevel 1 (
        popd
        exit /b 1
    )
)
popd

%PYTHON_EXE% -c "import ytdlp_rust_core as core; print('[Rust] Installed', core.__version__); raise SystemExit(core.__version__ != '0.3.0')"
exit /b %ERRORLEVEL%
