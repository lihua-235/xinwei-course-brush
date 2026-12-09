@echo off
chcp 65001 >nul
title 芯位 - 查看进度（只看还要刷的课）
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

rem 找 Python：py -3 / python / python3 / 常见安装目录（避开 Microsoft Store 的 0 字节占位符）
set "PY="
call :try_cmd py -3
if defined PY goto :run
call :try_cmd python
if defined PY goto :run
call :try_cmd python3
if defined PY goto :run
call :try_path "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if defined PY goto :run
call :try_path "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if defined PY goto :run
call :try_path "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if defined PY goto :run
call :try_path "%ProgramFiles%\Python312\python.exe"
if defined PY goto :run

echo [错误] 没有找到可用的 Python
pause
exit /b 1

:run
rem --list --reuse-only：只读；复用 session.json，绝不重新登录，也不占单实例锁
rem 所以刷课进行中也可以随时双击本文件看进度
"%PY%" multi.py --list --reuse-only %*
echo.
echo 说明：上面只列「还要刷」的课；想看含已刷完的全部 23 门，在命令行加 --all：
echo     python multi.py --list --all --reuse-only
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
