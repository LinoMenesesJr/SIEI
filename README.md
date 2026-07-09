# SIEI – Sistema de Identificación de Estado de Infraestructura

Herramienta de análisis automatizado de daños post-evento en infraestructura
urbana a partir de imágenes de dron (mosaico .tif) y un modelo de visión por IA.

---

## ¿Qué hace?

1. **Divide el mosaico .tif** en teselas (ej: 50m × 50m) con solapamiento configurable
2. **Para cada tesela**, descarga la imagen de referencia PRE-EVENTO (ESRI World Imagery)
   y recorta el mosaico drone POST-EVENTO
3. **Envía ambas imágenes al modelo de visión** con el prompt configurado
4. **El modelo detecta las edificaciones** y las clasifica en:
   - 🔴 `derrumbado`
   - 🟠 `posiblemente afectado`
   - 🟢 `no afectado`
   - 🟡 `revision humana`
5. **Genera los outputs** en la carpeta de resultados configurada

---

## Inicio rápido (proyecto nuevo)

### 1. Copia la carpeta SIEI a tu proyecto

```
mi_proyecto/
├── SIEI/           ← Esta carpeta
└── mi_vuelo.tif    ← Tu mosaico de dron
```

### 2. Instala las dependencias

```bash
pip install -r SIEI/requirements.txt
```

### 3. Edita el config.yaml

Abre `SIEI/config.yaml` y configura:

```yaml
tif_path: "../mi_vuelo.tif"   # Ruta a tu .tif (relativa o absoluta)
output_dir: "resultados"

tiling:
  tile_size_meters: 50        # Resolución de las teselas

api:
  key: "sk-tu-api-key-aqui"   # Tu API key de OpenCode (u otro proveedor)
  model: "minimax-m3"
```

### 4. Ejecuta el análisis

```bash
# Modo prueba: procesa 15 tiles para verificar que todo funciona
python SIEI/run_analysis.py

# Modo completo: procesa todo el mosaico
python SIEI/run_analysis.py --full
```

---

## Opciones de ejecución

| Comando | Descripción |
|---------|-------------|
| `python run_analysis.py` | Procesa 15 tiles de prueba |
| `python run_analysis.py --full` | Procesa el mosaico completo |
| `python run_analysis.py --config otro.yaml` | Usa un archivo de config diferente |

---

## Archivos de salida

Todos los resultados se guardan en la carpeta `output_dir` configurada:

```
resultados/
├── reporte_infraestructura.csv        ← Tabla completa de edificaciones
├── reporte_infraestructura.geojson    ← Capa de puntos para QGIS/ArcGIS
├── reporte_cuadriculas.geojson        ← Capa de zonificación (grid)
├── resumen_ejecutivo.md               ← Resumen estadístico del análisis
├── costos_procesamiento.txt           ← Log de tokens y costos por tile
├── tiles_procesados.json              ← Checkpoint para reanudar ejecuciones
├── derrumbado/                        ← Imágenes antes/después colapsadas
├── posiblemente_afectado/             ← Imágenes con daño parcial
├── no_afectado/                       ← Imágenes sin daño
├── revision_humana/                   ← Casos dudosos para revisión manual
└── temp/                              ← Recortes temporales de tiles
```

---

## Reanudación automática

Si el proceso se interrumpe (corte de luz, error de red, etc.), simplemente
vuelve a ejecutarlo con el mismo comando. El sistema detecta los tiles ya
procesados en `tiles_procesados.json` y continúa desde donde quedó.

---

## Configuración del prompt

El prompt en `config.yaml` está diseñado para análisis de daños sísmicos en
zonas urbanas. Puedes modificarlo para adaptarlo a:
- Otro tipo de evento (inundación, deslizamiento, explosión)
- Otro tipo de infraestructura (vialidad, puentes, vegetación)
- Otro idioma

---

## Modelos compatibles

El sistema es compatible con cualquier modelo de visión que acepte el formato
de la API de OpenAI (`chat/completions` con imágenes en base64). Ejemplos:

| Proveedor | Modelo | `url` |
|-----------|--------|-------|
| OpenCode (minimax-m3) | `minimax-m3` | `https://opencode.ai/zen/go/v1/chat/completions` |
| OpenAI | `gpt-4o` | `https://api.openai.com/v1/chat/completions` |
| Anthropic (via proxy) | `claude-3-5-sonnet-20241022` | depende del proxy |

---

## Ejecución con Docker (Recomendado)

Para evitar configurar Python y resolver dependencias GIS locales (`GDAL`, `PROJ`), puedes ejecutar SIEI en un contenedor Docker utilizando **Docker Compose**:

### 1. Construir la imagen del contenedor
```bash
docker compose build
```

### 2. Entrar a la consola interactiva de Linux en Docker
Para entrar directamente a una terminal de Linux (`bash`) dentro del contenedor con todos los archivos de tu proyecto disponibles y correr comandos de forma interactiva:
```bash
docker compose run --rm siei bash
```
Una vez dentro de la consola del contenedor, puedes correr la herramienta manualmente:
* **Ver opciones de ayuda**:
  ```bash
  python run_analysis.py --help
  ```
* **Ejecutar el análisis en modo prueba**:
  ```bash
  python run_analysis.py
  ```
* **Ejecutar el análisis completo**:
  ```bash
  python run_analysis.py --full
  ```

### 3. Ejecución directa sin entrar a la terminal
Si prefieres correrlo directamente desde tu terminal local sin entrar a la consola del contenedor:
* **Modo Prueba**:
  ```bash
  docker compose run --rm siei
  ```
* **Modo Completo**:
  ```bash
  docker compose run --rm siei --full
  ```

---

## Requisitos (Ejecución Nativa)

- Python 3.10+
- Las librerías en `requirements.txt`
- Una API key válida del proveedor configurado
- Conexión a internet (para descargar imágenes de referencia de ESRI)
