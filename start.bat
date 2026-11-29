@echo off
chcp 65001 >nul
title 研小报启动器
setlocal

REM ============ 项目目录（脚本所在目录） ============
set "PROJECT_DIR=%~dp0"
cd /d "%PROJECT_DIR%"

REM ============ Python 解释器（依赖装在 anaconda） ============
set "PYTHON=C:\Users\sunt\anaconda3\python.exe"

echo ==============================================
echo    研小报 · deep research 启动器
echo ==============================================
echo.

REM 检查 .env
if not exist ".env" (
    echo [警告] 未找到 .env 文件，请先复制 .env.example 并填入 API key
    echo.
)

REM 检查前端依赖
if not exist "node_modules" (
    echo [提示] 未找到 node_modules，正在安装前端依赖...
    call npm install
    echo.
)

REM 启动后端（端口 8000）
echo [1/2] 启动后端 http://127.0.0.1:8000 ...
start "研小报-后端" /d "%PROJECT_DIR%" cmd /k "%PYTHON% backend\serve.py"

REM 启动前端（端口 5173）
echo [2/2] 启动前端 http://localhost:5173 ...
start "研小报-前端" /d "%PROJECT_DIR%" cmd /k "npm run dev"

echo.
echo 已启动两个窗口：
echo    后端  http://127.0.0.1:8000
echo    前端  http://localhost:5173
echo.
echo 关闭对应窗口即可停止对应服务。本窗口可关闭。
echo.
pause
endlocal
