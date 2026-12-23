@echo off
cd /d "%~dp0"
if "%PORT%"=="" set PORT=5000
echo Starting ExamFlow - Exam Hall Allocator (Python + SQLite) on http://127.0.0.1:%PORT%/ ...
where python >nul 2>nul && (
    python backend\server.py
    goto :end
)
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" backend\server.py
    goto :end
)
py -3 backend\server.py
:end
pause
