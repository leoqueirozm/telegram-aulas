@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    python -m venv --without-pip .venv
    if errorlevel 1 goto erro
)
".venv\Scripts\python.exe" -c "import tkinter, telethon, cryptg, pystray, PIL; assert PIL.__version__ == '13.0.0'" >nul 2>&1
if errorlevel 1 (
    python -m pip --python ".venv\Scripts\python.exe" install --require-hashes -r requirements.txt
    if errorlevel 1 goto erro
)
start "Telegram Aulas" ".venv\Scripts\pythonw.exe" "%~dp0app.py"
exit /b 0

:erro
echo Nao foi possivel iniciar o Telegram Aulas. Confira a mensagem acima e a instalacao do Python.
pause
exit /b 1
