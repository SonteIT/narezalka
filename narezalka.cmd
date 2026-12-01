@echo off
setlocal
cd /d "%~dp0"

rem Already running? Just open it.
powershell -NoProfile -Command "try { $c = New-Object Net.Sockets.TcpClient; $c.Connect('127.0.0.1', 8765); $c.Dispose(); Start-Process 'http://127.0.0.1:8765'; exit 0 } catch { exit 1 }"
if %errorlevel%==0 goto :end

rem First start can take a few seconds: open the browser meanwhile.
start "" /b powershell -NoProfile -Command "Start-Sleep 5; Start-Process 'http://127.0.0.1:8765'"

echo Starting narezalka. Open http://127.0.0.1:8765
echo Press Ctrl+C in this window to stop it.
".venv\Scripts\python.exe" -m studio.server

:end
endlocal
