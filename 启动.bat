@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where pyw >nul 2>nul && goto usepyw
where pythonw >nul 2>nul && goto usepythonw
goto usepython

:usepyw
start "" pyw -3 main.py
goto end

:usepythonw
start "" pythonw main.py
goto end

:usepython
python main.py
goto end

:end
endlocal
