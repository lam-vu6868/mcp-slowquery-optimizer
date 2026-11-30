@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/2] Khoi dong DB chinh 3307 (mcp_mysql_db)...
docker start mcp_mysql_db
if errorlevel 1 (
  echo LOI: Khong start duoc mcp_mysql_db. Hay mo Docker Desktop truoc roi chay lai.
  pause
  exit /b 1
)
echo Bat lab 3309 / 3308 neu da co (khong bat buoc)...
docker start mcp_validation_lab_db 2>nul || echo   - Chua co lab 3309: Trang 3/4/6 se khong do duoc.
docker start mcp_write_lab_db 2>nul || echo   - Chua co Write Lab 3308: Validation chinh thuc Trang 6 se khong chay.
echo Cho MySQL san sang 15 giay...
timeout /t 15 /nobreak >nul
echo Cai/cap nhat thu vien Python (requirements.txt)...
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt
echo [2/2] Mo Dashboard tai http://127.0.0.1:8501
".venv\Scripts\streamlit.exe" run dashboard/app.py --server.address 127.0.0.1 --server.port 8501
pause
