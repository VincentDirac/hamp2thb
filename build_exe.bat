@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"
echo 正在打包 hamp2thb.exe ...
python -m PyInstaller --noconfirm --clean --onefile --console --name hamp2thb --distpath dist --workpath build --specpath build hamp2thb.py
if errorlevel 1 (
  echo.
  echo 打包失败：请确认已安装 Python 并执行过  python -m pip install pyinstaller
  echo.
  pause
  exit /b 1
)
echo.
echo 完成：dist\hamp2thb.exe
echo 双击即可打开网页界面；命令行用法：hamp2thb.exe --help
echo.
pause
endlocal
