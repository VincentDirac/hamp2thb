@echo off
chcp 936 >nul
cd /d "%~dp0"
title hamp to THBWiki
echo.
echo   正在启动 hamp 到 THBWiki 摊位表工具
echo   浏览器会自动打开；这个黑窗口不要关，关了服务就停。
echo.

set "PY="
python --version >nul 2>nul && set "PY=python"
if not defined PY py -3 --version >nul 2>nul && set "PY=py -3"
if not defined PY (
  echo   [X] 没找到 Python。请先安装 Python 3.8 或更高版本，
  echo       安装时勾选 Add Python to PATH，装好后再双击本文件。
  echo.
  pause
  exit /b 1
)

%PY% hamp2thb.py --serve
set "CODE=%ERRORLEVEL%"
if "%CODE%"=="0" exit /b 0
echo.
if "%CODE%"=="2" (
  echo   [X] 端口 8765 被别的程序占用，服务没能起来。
  echo       关掉占用它的程序，或右键编辑本文件，把 --serve 改成 --serve --port 8770
) else (
  echo   [X] 启动失败，上面那段报错就是原因。
  echo       常见原因：hamp2thb.py 不在本文件同一目录；或 Python 版本太低。
)
echo.
pause
