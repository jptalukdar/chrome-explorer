@echo off
setlocal

:: Usage: install.bat <EXTENSION_ID>
:: Example: install.bat abcdefghijklmnopqrstuvwxyz012345
::
:: Find your extension ID at chrome://extensions (enable Developer mode)

if "%~1"=="" (
  echo Usage: install.bat ^<EXTENSION_ID^>
  echo.
  echo Find your extension ID at chrome://extensions ^(enable Developer mode^)
  exit /b 1
)

set "EXT_ID=%~1"
set "SCRIPT_DIR=%~dp0"
set "HOST_SCRIPT=%SCRIPT_DIR%recorder_host.py"
set "MANIFEST_SRC=%SCRIPT_DIR%com.localnetworkrecorder.recorder.json"
set "MANIFEST_DEST=%APPDATA%\Google\Chrome\NativeMessagingHosts\com.localnetworkrecorder.recorder.json"
set "REG_KEY=HKCU\Software\Google\Chrome\NativeMessagingHosts\com.localnetworkrecorder.recorder"

:: Verify Python 3 is available
python --version >nul 2>&1
if errorlevel 1 (
  echo ERROR: python not found in PATH. Install Python 3 and try again.
  exit /b 1
)

:: Create NativeMessagingHosts directory if needed
if not exist "%APPDATA%\Google\Chrome\NativeMessagingHosts" (
  mkdir "%APPDATA%\Google\Chrome\NativeMessagingHosts"
)

:: Resolve Python path
for /f "delims=" %%i in ('where python') do set "PYTHON_PATH=%%i" & goto :found_python
:found_python

:: Write the host manifest with real paths
(
  echo {
  echo   "name": "com.localnetworkrecorder.recorder",
  echo   "description": "Local Network Recorder file streaming host",
  echo   "path": "%PYTHON_PATH%",
  echo   "type": "stdio",
  echo   "allowed_origins": ["chrome-extension://%EXT_ID%/"],
  echo   "_script": "%HOST_SCRIPT:\=\\%"
  echo }
) > "%MANIFEST_DEST%"

:: The Chrome native messaging host manifest "path" must point to the executable.
:: We use a wrapper approach: path = python.exe, and the script is passed as an arg.
:: However Chrome passes the script path via a separate mechanism for Python hosts.
:: Instead, write a small .bat launcher that Chrome can invoke directly.
set "LAUNCHER=%SCRIPT_DIR%recorder_host_launcher.bat"
(
  echo @echo off
  echo python "%HOST_SCRIPT%" %%*
) > "%LAUNCHER%"

:: Rewrite manifest to point to launcher bat (Chrome can launch .bat on Windows)
(
  echo {
  echo   "name": "com.localnetworkrecorder.recorder",
  echo   "description": "Local Network Recorder file streaming host",
  echo   "path": "%LAUNCHER:\=\\%",
  echo   "type": "stdio",
  echo   "allowed_origins": ["chrome-extension://%EXT_ID%/"]
  echo }
) > "%MANIFEST_DEST%"

:: Register in Windows registry
reg add "%REG_KEY%" /ve /t REG_SZ /d "%MANIFEST_DEST%" /f >nul

echo.
echo Installation complete!
echo   Extension ID : %EXT_ID%
echo   Host manifest: %MANIFEST_DEST%
echo   Registry key : %REG_KEY%
echo.
echo Reload the extension at chrome://extensions, then open the popup.
echo You should see "Host connected" in the Streaming section.
echo.

endlocal
