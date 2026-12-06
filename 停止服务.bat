@echo off
set found=0
for /f "tokens=5" %%a in ('netstat -ano ^| findstr "127.0.0.1:5000" ^| findstr "LISTENING"') do (
    taskkill /f /pid %%a >nul 2>&1
    echo 已停止进程 %%a
    set found=1
)
if "%found%"=="0" echo 未发现正在运行的服务，端口 5000 空闲。
timeout /t 3 >nul