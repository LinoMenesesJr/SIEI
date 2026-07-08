@echo off
title SIEI - Iniciar Analisis

echo =================================================================
echo   SIEI - Sistema de Identificacion de Estado de Infraestructura
echo =================================================================
echo(

rem Buscar dinamicamente cualquier instalacion existente de Python en las carpetas comunes
for /d %%d in ("%LocalAppData%\Programs\Python\Python*") do (
    if exist "%%d\python.exe" set "PATH=%%d;%%d\Scripts;%PATH%"
)
for /d %%d in ("%ProgramFiles%\Python*") do (
    if exist "%%d\python.exe" set "PATH=%%d;%%d\Scripts;%PATH%"
)

rem Verificar si Python responde
python -V >nul 2>&1
if errorlevel 1 goto nopython

rem Capturar unicamente la primera ruta (el Python activo con prioridad)
set "FIRST_PYTHON="
for /f "delims=" %%i in ('where python') do (
    if not defined FIRST_PYTHON set "FIRST_PYTHON=%%i"
)

rem Verificar si el Python activo esta en WindowsApps
echo %FIRST_PYTHON% | findstr /i "WindowsApps" >nul
if %errorlevel% EQU 0 goto nopython

set PYTHON_OK=1
goto checkinstall

:nopython
set PYTHON_OK=0

:checkinstall
if "%PYTHON_OK%"=="1" goto skipinstall

echo [INFO] Python real no esta instalado en este sistema.
echo [*] Iniciando la descarga e instalacion automatica de Python 3.11...
echo(

rem Descargar instalador oficial de Python para Windows (64 bits)
curl -L -o python-installer.exe https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe
if errorlevel 1 goto errdownload

rem Instalar silenciosamente agregando al PATH y para todos los usuarios
echo [*] Instalando Python silenciosamente. Esto puede tardar 1 o 2 minutos...
start /wait python-installer.exe /quiet InstallAllUsers=1 PrependPath=1 Include_test=0
del python-installer.exe

rem Cargar rutas de instalacion por defecto tras instalar
for /d %%d in ("%LocalAppData%\Programs\Python\Python*") do (
    if exist "%%d\python.exe" set "PATH=%%d;%%d\Scripts;%PATH%"
)
for /d %%d in ("%ProgramFiles%\Python*") do (
    if exist "%%d\python.exe" set "PATH=%%d;%%d\Scripts;%PATH%"
)

rem Doble verificacion
python -V >nul 2>&1
if errorlevel 1 goto errpath
echo [OK] Python instalado y configurado con exito.
echo(
goto skipinstall

:errdownload
echo [ERROR] No se pudo descargar el instalador de Python automaticamente.
echo Por favor, verifique su conexion a Internet o instalelo manualmente desde:
echo https://www.python.org/downloads/
echo(
pause
exit /b 1

:errpath
echo(
echo [ERROR] Python se instalo pero la consola actual no ha actualizado el PATH de Windows.
echo Por favor, cierre esta ventana y vuelva a abrir 'SIEI_iniciar.bat'
echo para que los cambios surtan efecto.
echo(
pause
exit /b 1

:skipinstall

rem Instalar/actualizar dependencias necesarias utilizando contexto de usuario para evitar problemas de permisos
echo [*] Verificando e instalando dependencias (requirements.txt)...
python -m pip install --upgrade --user pip >nul 2>nul
python -m pip install --user -r requirements.txt
if errorlevel 1 goto errpip
goto askfile

:errpip
echo(
echo [Warning] Hubo un problema al instalar algunas dependencias de requirements.txt.
echo Asegurese de tener conexion a Internet. Intentando continuar de todas formas...
echo(

:askfile
cls
echo =================================================================
echo   SIEI - Sistema de Identificacion de Estado de Infraestructura
echo =================================================================
echo(

rem Solicitar API Key
echo Ingrese su API Key de OpenCode (o presione Enter para usar la de config.yaml):
echo(
set /p API_INPUT="API Key: "

rem Solicitar el archivo TIF
echo(
echo Arrastre y suelte aqui el archivo .tif del mosaico que desea analizar
echo (o escriba la ruta completa del archivo) y presione Enter:
echo(
set /p TIF_RAW="Ruta del TIF: "

rem Limpiar comillas si el usuario arrastro el archivo
set TIF_PATH=%TIF_RAW:"=%

if not exist "%TIF_PATH%" goto errfile
goto askmode

:errfile
echo(
echo [ERROR] No se pudo encontrar el archivo especificado en la ruta:
echo "%TIF_PATH%"
echo(
pause
exit /b 1

:askmode
rem Solicitar tipo de ejecucion
echo(
echo Seleccione el modo de analisis:
echo [1] Analisis COMPLETO (Procesa la imagen completa)
echo [2] Analisis de PRUEBA (Procesa una malla de 30 celdas del centro para verificar costo/calidad)
echo(
set /p MODE_OPT="Seleccion [1 o 2]: "

echo(
echo =================================================================
echo   INICIANDO PROCESAMIENTO
echo =================================================================
echo Mosaico: %TIF_PATH%
echo(

if "%API_INPUT%"=="" goto nokey

if "%MODE_OPT%"=="1" goto runfullkey
python run_analysis.py --tif "%TIF_PATH%" --key "%API_INPUT%"
goto runend

:runfullkey
python run_analysis.py --full --tif "%TIF_PATH%" --key "%API_INPUT%"
goto runend

:nokey
if "%MODE_OPT%"=="1" goto runfull
python run_analysis.py --tif "%TIF_PATH%"
goto runend

:runfull
python run_analysis.py --full --tif "%TIF_PATH%"

:runend
echo(
echo =================================================================
echo   PROCESO TERMINADO
echo =================================================================
echo Presione cualquier tecla para cerrar esta ventana...
pause > nul
