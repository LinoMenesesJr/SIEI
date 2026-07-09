FROM python:3.11

# Instalar herramientas básicas del sistema necesarias para GIS
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Instalar dependencias de Python
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copiar el código fuente
COPY . .

# Entrada por defecto
ENTRYPOINT ["python", "run_analysis.py"]
