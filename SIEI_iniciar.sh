#!/bin/bash

clear
echo "================================================================="
echo "  SIEI - Sistema de Identificacion de Estado de Infraestructura"
echo "================================================================="
echo

# Verificar si python3 esta instalado
if ! command -v python3 &> /dev/null; then
    echo "[ERROR] Python 3 no está instalado en este sistema Linux."
    echo "Por favor, instálelo usando: sudo apt update && sudo apt install python3 python3-pip python3-venv"
    echo
    read -p "Presione Enter para salir..."
    exit 1
fi

# Instalar dependencias necesarias
echo "[*] Verificando e instalando dependencias (requirements.txt)..."
python3 -m pip install --upgrade pip &> /dev/null
python3 -m pip install --user -r requirements.txt
if [ $? -ne 0 ]; then
    echo
    echo "[Warning] Hubo un problema al instalar algunas dependencias."
    echo "Asegurese de tener conexion a Internet. Intentando continuar..."
    echo
fi

clear
echo "================================================================="
echo "  SIEI - Sistema de Identificacion de Estado de Infraestructura"
echo "================================================================="
echo

# Solicitar API Key
echo "Ingrese su API Key de OpenCode (o presione Enter para usar la de config.yaml):"
echo
read -p "API Key: " API_INPUT

# Solicitar el archivo TIF
echo
echo "Arrastre y suelte aqui el archivo .tif del mosaico que desea analizar"
echo "(o escriba la ruta completa del archivo) y presione Enter:"
echo
read -p "Ruta del TIF: " TIF_RAW

# Limpiar comillas de la ruta si las hay
TIF_PATH=$(echo "$TIF_RAW" | tr -d '"' | tr -d "'")

if [ ! -f "$TIF_PATH" ]; then
    echo
    echo "[ERROR] No se pudo encontrar el archivo especificado en la ruta:"
    echo "\"$TIF_PATH\""
    echo
    read -p "Presione Enter para salir..."
    exit 1
fi

# Solicitar tipo de ejecucion
echo
echo "Seleccione el modo de analisis:"
echo "[1] Analisis COMPLETO (Procesa la imagen completa)"
echo "[2] Analisis de PRUEBA (Procesa una malla de 30 celdas del centro para verificar costo/calidad)"
echo
read -p "Seleccion [1 o 2]: " MODE_OPT

echo
echo "================================================================="
echo "  INICIANDO PROCESAMIENTO"
echo "================================================================="
echo "Mosaico: $TIF_PATH"
echo

# Ejecutar segun las opciones seleccionadas
ARGS=""
if [ "$MODE_OPT" = "1" ]; then
    ARGS="--full"
fi

if [ -n "$API_INPUT" ]; then
    python3 run_analysis.py --tif "$TIF_PATH" --key "$API_INPUT" $ARGS
else
    python3 run_analysis.py --tif "$TIF_PATH" $ARGS
fi

echo
echo "================================================================="
echo "  PROCESO TERMINADO"
echo "================================================================="
read -p "Presione Enter para cerrar esta ventana..."
