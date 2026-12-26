@echo off
chcp 65001 >nul
cd /d "%~dp0.."
echo ============================================================
echo  Ejecucion PARALELA del bucle de refactorizacion
echo  Configuracion del .env. 2 workers. Salida en vivo.
echo  Cierra la ventana para detenerla (se reanuda al relanzar).
echo ============================================================
.venv\Scripts\python.exe run_parallel.py -n 2
echo.
echo ============================================================
echo  Proceso terminado. Presiona una tecla para cerrar.
echo ============================================================
pause >nul