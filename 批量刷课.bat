@echo off
chcp 65001 >nul
title 芯位 - 多课程批量刷课
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

rem ======================================================================
rem  查找可用的 Python：py -3 / python / python3 / 常见安装目录
rem  （比原来只用 where python 稳：Microsoft Store 的 python.exe 是 0 字节占位符，
rem    where 能找到但跑不起来，会直接弹应用商店）
rem ======================================================================
set "PY="
call :try_cmd py -3
if defined PY goto :run
call :try_cmd python
if defined PY goto :run
call :try_cmd python3
if defined PY goto :run
call :try_path "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" -3
if defined PY goto :run
call :try_path "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if defined PY goto :run
call :try_path "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if defined PY goto :run
call :try_path "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if defined PY goto :run
call :try_path "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
if defined PY goto :run
call :try_path "%ProgramFiles%\Python312\python.exe"
if defined PY goto :run
call :try_path "%ProgramFiles%\Python311\python.exe"
if defined PY goto :run

echo ============================================================
echo  [错误] 没有找到可用的 Python 3.8+
echo ============================================================
echo  请先安装：https://www.python.org/downloads/
echo  安装时勾选 "Add python.exe to PATH"，装完重开本窗口。
echo ============================================================
pause
exit /b 1

:run
echo 使用 Python：%PY%
echo.

%PY% -c "import requests, brotli" >nul 2>nul
if not errorlevel 1 goto :go

echo 首次运行，正在安装依赖（requests / brotli）...
%PY% -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple --quiet
%PY% -c "import requests, brotli" >nul 2>nul
if errorlevel 1 (
    echo [错误] 依赖安装失败，请手动执行：
    echo     %PY% -m pip install -r requirements.txt
    pause
    exit /b 1
)
echo 依赖安装完成。
echo.

:go
%PY% multi.py %*
echo.
pause
exit /b 0

rem ----------------------------------------------------------------------
:try_cmd
set "_cmd=%~1"
set "_arg=%~2"
%_cmd% %_arg% -c "import sys;sys.exit(0 if sys.version_info>=(3,8) else 1)" >nul 2>nul
if errorlevel 1 exit /b 1
if defined _arg (set PY=%_cmd% %_arg%) else (set PY=%_cmd%)
exit /b 0

rem ----------------------------------------------------------------------
:try_path
if not exist "%~1" exit /b 1
"%~1" %~2 -c "import sys;sys.exit(0 if sys.version_info>=(3,8) else 1)" >nul 2>nul
if errorlevel 1 exit /b 1
if "%~2"=="" (set PY="%~1") else (set PY="%~1" %~2)
exit /b 0
