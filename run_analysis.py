"""
run_analysis.py
SIEI – Sistema de Identificación de Estado de Infraestructura

Punto de entrada principal. Lee la configuración de config.yaml y orquesta
todo el análisis de daños sobre el mosaico .tif entregado.

Uso:
    python run_analysis.py              # Procesa un lote de prueba (15 tiles)
    python run_analysis.py --full       # Procesa el mosaico completo
    python run_analysis.py --config mi_config.yaml   # Config personalizado
"""

import os
import sys
import time
import glob
import re
import yaml
import json
import pandas as pd
import rasterio
from rasterio.warp import calculate_default_transform, reproject, Resampling
from tqdm import tqdm
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

# Módulos SIEI
from core import tiling, imagery, vision, database, reports

MOCK_MODE = False


def send_telegram_message(cfg, text):
    """Envía un mensaje de texto al chat de Telegram configurado."""
    tg_cfg = cfg.get("telegram", {})
    if not tg_cfg.get("enabled", False):
        return
    token = tg_cfg.get("token")
    chat_id = tg_cfg.get("chat_id")
    if not token or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print(f"[Telegram Warning] No se pudo enviar el mensaje: {e}")


# =============================================================================
# Carga de configuración
# =============================================================================

def load_config(config_path="config.yaml"):
    """Carga y valida el archivo de configuración YAML."""
    if not os.path.exists(config_path):
        print(f"[ERROR] No se encontró el archivo de configuración: {config_path}")
        sys.exit(1)

    with open(config_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    # Intentar cargar desde apis.json si existe en la misma carpeta o el directorio actual
    apis = []
    config_dir = os.path.dirname(os.path.abspath(config_path))
    json_path = os.path.join(config_dir, "apis.json")
    if not os.path.exists(json_path) and os.path.exists("apis.json"):
        json_path = "apis.json"

    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                json_data = json.load(f)
                if isinstance(json_data, dict) and "apis" in json_data:
                    apis = json_data["apis"]
                    print(f"[INFO] Se cargó el pool de APIs desde {json_path} ({len(apis)} APIs encontradas).")
        except Exception as e:
            print(f"[WARNING] No se pudo leer {json_path}: {e}")

    # Si no se cargó nada desde apis.json, usar la configuración del yaml
    if not apis:
        if "apis" in cfg:
            apis = cfg["apis"]
        elif "api" in cfg:
            if isinstance(cfg["api"], list):
                apis = cfg["api"]
            elif isinstance(cfg["api"], dict):
                apis = [cfg["api"]]

    valid_apis = []
    if isinstance(apis, list):
        for item in apis:
            if isinstance(item, dict):
                valid_apis.append(item)

    cfg["_valid_apis"] = valid_apis
    return cfg


def resolve_tif_path(cfg, config_dir):
    """
    Resuelve la ruta al .tif.
    Si es relativa, la busca en el directorio del config.yaml.
    Si solo se indica un nombre, busca también en el directorio actual.
    """
    tif_raw = cfg.get("tif_path", "")
    if not tif_raw:
        # Ir directo a auto-detección
        pass
    else:
        if os.path.isabs(tif_raw) and os.path.isfile(tif_raw):
            return tif_raw

        # Ruta relativa al directorio del config
        candidate = os.path.join(config_dir, tif_raw)
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)

        # Ruta relativa al directorio actual
        if os.path.isfile(tif_raw):
            return os.path.abspath(tif_raw)

    # Auto-detección: buscar el único .tif en el directorio del config
    tifs = glob.glob(os.path.join(config_dir, "*.tif")) + \
           glob.glob(os.path.join(config_dir, "*.tiff"))
    if len(tifs) == 1:
        print(f"[Auto-detección] .tif encontrado: {tifs[0]}")
        return os.path.abspath(tifs[0])
    elif len(tifs) > 1:
        print(f"[ERROR] Hay múltiples archivos .tif en la carpeta. "
              f"Especifica cuál usar en 'tif_path' del config.yaml:")
        for t in tifs:
            print(f"  - {os.path.basename(t)}")
        sys.exit(1)

    print(f"[ERROR] No se encontró el archivo .tif: {tif_raw}")
    sys.exit(1)


def check_and_reproject_tif(tif_path, output_dir):
    """
    Verifica si el TIF está en WGS84 (EPSG:4326). Si no lo está,
    lo reproyecta automáticamente a EPSG:4326 y lo guarda en la carpeta temporal.
    Retorna la ruta al TIF en formato WGS84 (el original o el reproyectado).
    """
    with rasterio.open(tif_path) as src:
        crs = src.crs
        if crs and crs.to_epsg() == 4326:
            return tif_path

        print(f"\n[Auto-proyección] CRS detectado: {crs}. Reproyectando a WGS84 (EPSG:4326)...")
        dst_crs = 'EPSG:4326'
        
        # Calcular la transformación y dimensiones para la nueva proyección
        transform, width, height = calculate_default_transform(
            src.crs, dst_crs, src.width, src.height, *src.bounds
        )
        
        os.makedirs(output_dir, exist_ok=True)
        wgs84_tif_path = os.path.join(output_dir, "mosaico_wgs84.tif")
        
        # Si ya se reproyectó en una ejecución previa, reusarla
        if os.path.exists(wgs84_tif_path):
            print(f"[Auto-proyección] Reusando reproyección existente: {wgs84_tif_path}\n")
            return wgs84_tif_path

        kwargs = src.meta.copy()
        kwargs.update({
            'crs': dst_crs,
            'transform': transform,
            'width': width,
            'height': height
        })

        with rasterio.open(wgs84_tif_path, 'w', **kwargs) as dst:
            for i in range(1, src.count + 1):
                reproject(
                    source=rasterio.band(src, i),
                    destination=rasterio.band(dst, i),
                    src_transform=src.transform,
                    src_crs=src.crs,
                    dst_transform=transform,
                    dst_crs=dst_crs,
                    resampling=Resampling.bilinear
                )
        print(f"[Auto-proyección] Reproyección completada con éxito en: {wgs84_tif_path}\n")
        return wgs84_tif_path


# =============================================================================
# Función de procesamiento de un tile (ejecutada en paralelo)
# =============================================================================

def process_tile(tile_info, bounds, step_lon, step_lat, tile_size_lon, tile_size_lat, cols, rows,
                 tif_path, ref_mosaico_path, temp_dir, api_cfg, prompt, prompt_verificacion, verif_cfg, main_cfg=None):
    """
    Procesa una tesela individual usando el nuevo flujo con contexto 3x3 y
    deduplicación por zona núcleo geométrica.

    Modos:
      - "un_paso": Detección + Estado en una sola llamada sobre la imagen 3x3,
                   filtrando las edificaciones que caen en el núcleo de la tesela.
      - "dos_pasos":
         1. Llamada sobre imagen 3x3 con prompt_verificacion para obtener la lista de
            estructuras (coordenadas x,y relativas).
         2. Conversión a coordenadas absolutas y filtrado por núcleo.
         3. Para cada estructura superviviente: llamada con prompt de análisis
            enviando el par enfocado antes/después (generado con crop_focused_pair).
    """
    r, c, lon_min, lat_min, lon_max, lat_max = tile_info
    tile_id = f"R{r:02d}_C{c:02d}"

    # Calcular bounds de la vecindad 3x3
    center_lon = (lon_min + lon_max) / 2.0
    center_lat = (lat_min + lat_max) / 2.0

    v3_lon_min = center_lon - 1.5 * tile_size_lon
    v3_lon_max = center_lon + 1.5 * tile_size_lon
    v3_lat_min = center_lat - 1.5 * tile_size_lat
    v3_lat_max = center_lat + 1.5 * tile_size_lat

    verif_img_size = verif_cfg.get("image_size_px", 1024)
    target_size_3x3 = (verif_img_size, verif_img_size)

    ref_3x3_path = os.path.join(temp_dir, f"{tile_id}_ref_3x3.png")
    post_3x3_path = os.path.join(temp_dir, f"{tile_id}_post_3x3.png")

    # Generar imágenes 3x3 (usando el mosaico de referencia local si existe)
    if ref_mosaico_path and os.path.exists(ref_mosaico_path):
        ok_ref = imagery.crop_local_reference_tile(
            ref_mosaico_path, v3_lon_min, v3_lat_min, v3_lon_max, v3_lat_max, ref_3x3_path, target_size=target_size_3x3
        )
    else:
        ok_ref = imagery.download_esri_reference(
            v3_lon_min, v3_lat_min, v3_lon_max, v3_lat_max, ref_3x3_path, target_size=target_size_3x3
        )
    ok_post = imagery.crop_drone_tile(
        tif_path, v3_lon_min, v3_lat_min, v3_lon_max, v3_lat_max, post_3x3_path, target_size=target_size_3x3
    )

    if not ok_ref or not ok_post:
        return tile_id, tile_info, None, {"prompt_tokens": 0, "completion_tokens": 0}, "Error al generar recortes 3x3 del tile."


    try:
        ref_3x3_b64 = imagery.encode_image_base64(ref_3x3_path)
        post_3x3_b64 = imagery.encode_image_base64(post_3x3_path)
    except Exception as e:
        return tile_id, tile_info, None, {"prompt_tokens": 0, "completion_tokens": 0}, f"Error al codificar imágenes 3x3: {e}"

    import math

    # Definir un área de filtro basada en la tesela central con un buffer de 5 metros para tolerancia
    # de estimación de coordenadas y permitir la captura en bordes de zonas inactivas.
    lat_avg = (lat_min + lat_max) / 2.0
    buffer_lon = 5.0 / (111000.0 * math.cos(math.radians(lat_avg)))
    buffer_lat = 5.0 / 111000.0

    filter_lon_min = lon_min - buffer_lon
    filter_lon_max = lon_max + buffer_lon
    filter_lat_min = lat_min - buffer_lat
    filter_lat_max = lat_max + buffer_lat

    mode = verif_cfg.get("modo", "dos_pasos")

    total_usage = {"prompt_tokens": 0, "completion_tokens": 0}
    final_infraestructuras = []

    if mode == "un_paso":
        if MOCK_MODE:
            eval_res = {
                "infraestructuras": [
                    {
                        "explicacion": "Edificación simulada para pruebas (mock).",
                        "tipo": "casa",
                        "estado": "no afectado",
                        "x": 50.0,
                        "y": 50.0,
                        "confianza": 0.99
                    }
                ]
            }
            usage = {"prompt_tokens": 100, "completion_tokens": 50}
            error = None
        else:
            eval_res, usage, error = vision.call_vision_model(
                ref_3x3_b64, post_3x3_b64, prompt, api_cfg, main_cfg=main_cfg
            )
        if usage:
            total_usage["prompt_tokens"] += usage.get("prompt_tokens", 0)
            total_usage["completion_tokens"] += usage.get("completion_tokens", 0)

        if error:
            return tile_id, tile_info, None, total_usage, f"Error en modelo (un_paso): {error}"

        detections = eval_res.get("infraestructuras", [])
        for d in detections:
            x_pct = d.get("x", 50.0)
            y_pct = d.get("y", 50.0)
            # Mapear de 3x3 a coordenadas absolutas
            blon = v3_lon_min + (x_pct / 100.0) * (v3_lon_max - v3_lon_min)
            blat = v3_lat_max - (y_pct / 100.0) * (v3_lat_max - v3_lat_min)

            # Filtrar por límites de la tesela central + buffer
            if filter_lon_min <= blon <= filter_lon_max and filter_lat_min <= blat <= filter_lat_max:
                # Recalcular x, y en términos del tile original
                tile_x_pct = ((blon - lon_min) / (lon_max - lon_min)) * 100.0
                tile_y_pct = ((lat_max - blat) / (lat_max - lat_min)) * 100.0
                d["x"] = tile_x_pct
                d["y"] = tile_y_pct
                final_infraestructuras.append(d)

        # Limpiar imágenes 3x3 temporales
        try:
            if os.path.exists(ref_3x3_path): os.remove(ref_3x3_path)
            if os.path.exists(post_3x3_path): os.remove(post_3x3_path)
        except Exception:
            pass

        return tile_id, tile_info, {"infraestructuras": final_infraestructuras}, total_usage, None

    else:
        # Modo "dos_pasos"
        # Paso 1: Detección estructural en 3x3
        if MOCK_MODE:
            eval_res = {
                "infraestructuras": [
                    {
                        "x": 50.0,
                        "y": 50.0,
                        "tipo": "casa"
                    }
                ]
            }
            usage = {"prompt_tokens": 100, "completion_tokens": 50}
            error = None
        else:
            eval_res, usage, error = vision.call_vision_model(
                ref_3x3_b64, post_3x3_b64, prompt_verificacion, api_cfg, main_cfg=main_cfg
            )
        if usage:
            total_usage["prompt_tokens"] += usage.get("prompt_tokens", 0)
            total_usage["completion_tokens"] += usage.get("completion_tokens", 0)

        if error:
            return tile_id, tile_info, None, total_usage, f"Error en modelo (dos_pasos - Paso 1): {error}"

        detections = eval_res.get("infraestructuras", [])
        confirmed_structures = []

        for d in detections:
            x_pct = d.get("x", 50.0)
            y_pct = d.get("y", 50.0)
            blon = v3_lon_min + (x_pct / 100.0) * (v3_lon_max - v3_lon_min)
            blat = v3_lat_max - (y_pct / 100.0) * (v3_lat_max - v3_lat_min)

            # Filtrar por límites de la tesela central + buffer
            if filter_lon_min <= blon <= filter_lon_max and filter_lat_min <= blat <= filter_lat_max:
                confirmed_structures.append((d.get("tipo", "casa"), blon, blat))

        # Paso 2: Clasificación de estado enfocada
        for idx, (tipo, blon, blat) in enumerate(confirmed_structures):
            ref_focus_path = os.path.join(temp_dir, f"{tile_id}_focus_{idx}_ref.png")
            post_focus_path = os.path.join(temp_dir, f"{tile_id}_focus_{idx}_post.png")

            # Calcular bounds del foco de 20 metros a cada lado
            lat_avg_f = blat
            half_lat_f = 20.0 / 111000.0
            half_lon_f = 20.0 / (111000.0 * math.cos(math.radians(lat_avg_f)))

            b_lon_min = blon - half_lon_f
            b_lon_max = blon + half_lon_f
            b_lat_min = blat - half_lat_f
            b_lat_max = blat + half_lat_f

            # Recortar la de referencia (antes) de forma 100% local a partir de la imagen 3x3 de contexto ya descargada
            ok_ref_f = imagery.crop_local_subimage(
                ref_3x3_path, v3_lon_min, v3_lat_min, v3_lon_max, v3_lat_max,
                ref_focus_path, b_lon_min, b_lat_min, b_lon_max, b_lat_max,
                target_size=(256, 256)
            )
            
            # Recortar la de dron (después) de forma local desde el mosaico TIF original a resolución nativa
            ok_post_f = imagery.crop_drone_tile(
                tif_path, b_lon_min, b_lat_min, b_lon_max, b_lat_max,
                post_focus_path, target_size=(256, 256)
            )

            if not ok_ref_f or not ok_post_f:
                continue

            try:
                ref_focus_b64 = imagery.encode_image_base64(ref_focus_path)
                post_focus_b64 = imagery.encode_image_base64(post_focus_path)
            except Exception:
                continue

            if MOCK_MODE:
                eval_res_f = {
                    "infraestructuras": [
                        {
                            "explicacion": "Clasificación simulada para pruebas (mock).",
                            "tipo": tipo,
                            "estado": "no afectado",
                            "x": 50.0,
                            "y": 50.0,
                            "confianza": 0.99
                        }
                    ]
                }
                usage_f = {"prompt_tokens": 100, "completion_tokens": 50}
                error_f = None
            else:
                eval_res_f, usage_f, error_f = vision.call_vision_model(
                    ref_focus_b64, post_focus_b64, prompt, api_cfg, main_cfg=main_cfg
                )
            if usage_f:
                total_usage["prompt_tokens"] += usage_f.get("prompt_tokens", 0)
                total_usage["completion_tokens"] += usage_f.get("completion_tokens", 0)

            if error_f:
                final_infraestructuras.append({
                    "tipo": tipo,
                    "estado": "revision humana",
                    "x": ((blon - lon_min) / (lon_max - lon_min)) * 100.0,
                    "y": ((lat_max - blat) / (lat_max - lat_min)) * 100.0,
                    "confianza": 0.5,
                    "explicacion": f"Error en clasificación: {error_f}"
                })
                continue

            focus_detections = eval_res_f.get("infraestructuras", [])
            if focus_detections:
                fd = focus_detections[0]
                fd["tipo"] = tipo
                
                # Refinar la coordenada basandonos en la respuesta del enfoque 256x256
                fd_x = fd.get("x", 50.0)
                fd_y = fd.get("y", 50.0)
                
                # half_m = 20 metros, el ancho total del recorte es 40 metros
                lat_avg = blat
                meters_to_lon = 1.0 / (111000.0 * math.cos(math.radians(lat_avg)))
                meters_to_lat = 1.0 / 111000.0
                
                # offset desde el centro (50%) en metros
                offset_x_m = ((fd_x - 50.0) / 100.0) * 40.0
                offset_y_m = ((50.0 - fd_y) / 100.0) * 40.0
                
                refined_blon = blon + (offset_x_m * meters_to_lon)
                refined_blat = blat + (offset_y_m * meters_to_lat)
                
                # Convertir la coordenada refinada a porcentaje del tile original
                fd["x"] = ((refined_blon - lon_min) / (lon_max - lon_min)) * 100.0
                fd["y"] = ((lat_max - refined_blat) / (lat_max - lat_min)) * 100.0
                
                final_infraestructuras.append(fd)

            # Limpiar archivos temporales de foco
            try:
                if os.path.exists(ref_focus_path): os.remove(ref_focus_path)
                if os.path.exists(post_focus_path): os.remove(post_focus_path)
            except Exception:
                pass

        # Limpiar imágenes 3x3 temporales
        try:
            if os.path.exists(ref_3x3_path): os.remove(ref_3x3_path)
            if os.path.exists(post_3x3_path): os.remove(post_3x3_path)
        except Exception:
            pass

        return tile_id, tile_info, {"infraestructuras": final_infraestructuras}, total_usage, None


# =============================================================================
# Generación de recortes enfocados por edificación (post-procesamiento)
# =============================================================================

def generate_focused_crops(global_buildings, tif_path, ref_mosaico_path, output_dirs):
    """
    Para cada edificación detectada, genera un par de imágenes enfocadas
    (antes/después) centradas en ella con buffer de 20m.
    Los guarda en la carpeta correspondiente a su estado.
    """
    if not global_buildings:
        return

    status_to_folder = {
        "derrumbado":           "derrumbado",
        "posiblemente afectado": "posiblemente_afectado",
        "no afectado":          "no_afectado",
        "revision humana":      "revision_humana",
    }

    print(f"\nGenerando recortes enfocados para {len(global_buildings)} edificaciones...")

    for b in tqdm(global_buildings, desc="Recortes"):
        bid    = b["id_infraestructura"]
        blon   = b["lon_wgs84"]
        blat   = b["lat_wgs84"]
        estado = b["estado"].lower().strip()
        folder = status_to_folder.get(estado, "revision_humana")

        ref_out  = os.path.join(output_dirs[folder], f"{bid}_antes.png")
        post_out = os.path.join(output_dirs[folder], f"{bid}_despues.png")

        imagery.crop_focused_pair(
            tif_path, ref_mosaico_path, blon, blat,
            half_m=20,
            ref_path=ref_out,
            post_path=post_out,
            target_size=(256, 256),
        )


# =============================================================================
# Main
# =============================================================================

def main():
    # ── Argumentos de línea de comandos ──────────────────────────────────────
    global MOCK_MODE
    MOCK_MODE = "--mock" in sys.argv
    run_full    = "--full" in sys.argv
    generate_crops = "--crops" in sys.argv
    config_path = next(
        (sys.argv[i + 1] for i, a in enumerate(sys.argv)
         if a == "--config" and i + 1 < len(sys.argv)),
        "config.yaml"
    )
    cli_tif = next(
        (sys.argv[i + 1] for i, a in enumerate(sys.argv)
         if a == "--tif" and i + 1 < len(sys.argv)),
        None
    )
    cli_key = next(
        (sys.argv[i + 1] for i, a in enumerate(sys.argv)
         if a == "--key" and i + 1 < len(sys.argv)),
        None
    )
    cli_coords = next(
        (sys.argv[i + 1] for i, a in enumerate(sys.argv)
         if a == "--coords" and i + 1 < len(sys.argv)),
        None
    )
    cli_model = next(
        (sys.argv[i + 1] for i, a in enumerate(sys.argv)
         if a == "--model" and i + 1 < len(sys.argv)),
        None
    )
    cli_output = next(
        (sys.argv[i + 1] for i, a in enumerate(sys.argv)
         if a == "--output" and i + 1 < len(sys.argv)),
        None
    )

    # ── Carga de configuración ────────────────────────────────────────────────
    config_dir = os.path.dirname(os.path.abspath(config_path))
    cfg = load_config(config_path)
    
    if cli_tif:
        cfg["tif_path"] = cli_tif
    if cli_key:
        if not cfg.get("_valid_apis"):
            default_api = cfg.get("api", {}) if isinstance(cfg.get("api"), dict) else {}
            default_api["key"] = cli_key
            if "url" not in default_api:
                default_api["url"] = "https://opencode.ai/zen/go/v1/chat/completions"
            if "model" not in default_api:
                default_api["model"] = "minimax-m3"
            cfg["_valid_apis"] = [default_api]
        else:
            for api_item in cfg["_valid_apis"]:
                api_item["key"] = cli_key

    # Validar que tengamos al menos una API key válida
    final_valid_apis = []
    for api_item in cfg.get("_valid_apis", []):
        key = api_item.get("key", "")
        if key and key != "sk-tu-api-key-aqui":
            if cli_model:
                api_item["model"] = cli_model
            final_valid_apis.append(api_item)

    if not final_valid_apis:
        if MOCK_MODE:
            final_valid_apis = [{"key": "mock-key", "url": "http://mock", "model": "mock-model"}]
        else:
            print("[ERROR] Debes configurar al menos una API key válida en config.yaml o usar --key antes de ejecutar.")
            sys.exit(1)

    cfg["_valid_apis"] = final_valid_apis

    if cli_output:
        cfg["output_dir"] = cli_output

    tif_path   = resolve_tif_path(cfg, config_dir)
    output_dir = cfg.get("output_dir", "resultados")
    if not os.path.isabs(output_dir):
        output_dir = os.path.join(config_dir, output_dir)

    # Auto-reproyección en caso de no estar en WGS84 (EPSG:4326)
    temp_dir = os.path.join(output_dir, "temp")
    tif_path = check_and_reproject_tif(tif_path, temp_dir)
    os.makedirs(temp_dir, exist_ok=True)

    # ── Descargar mosaico de referencia completo ──────────────────────────────
    ref_mosaico_path = os.path.join(temp_dir, "referencia_completa.tif")
    ok_ref_mosaico = False
    try:
        with rasterio.open(tif_path) as src:
            bounds = src.bounds
        ok_ref_mosaico = imagery.download_full_reference_mosaico(bounds, ref_mosaico_path)
    except Exception as e:
        print(f"[Warning] No se pudo descargar el mosaico de referencia completo: {e}")

    if not ok_ref_mosaico:
        print("[Warning] Se continuará con descargas de teselas individuales bajo demanda como fallback.")
        ref_mosaico_path = None

    tile_cfg = cfg.get("tiling", {})
    tile_size_m        = tile_cfg.get("tile_size_meters", 50)
    overlap_m          = tile_cfg.get("overlap_meters", 10)
    min_valid_coverage = tile_cfg.get("min_valid_coverage", 0.70)
    img_size           = tile_cfg.get("image_size_px", 512)

    # Inicializar el APIRotator para manejar el agotamiento de APIs
    api_cfg = vision.APIRotator(cfg["_valid_apis"])
    prompt  = cfg.get("prompt", "")
    prompt_verificacion = cfg.get("prompt_verificacion", "")
    verif_cfg = cfg.get("verificacion", {})

    # Obtener max_workers del archivo de configuración
    max_workers = 8
    if "api" in cfg and isinstance(cfg["api"], dict):
        max_workers = cfg["api"].get("max_workers", max_workers)
    elif "api" in cfg and isinstance(cfg["api"], list) and cfg["api"]:
        max_workers = cfg["api"][0].get("max_workers", max_workers)
    if "apis" in cfg and isinstance(cfg["apis"], list) and cfg["apis"]:
        max_workers = cfg["apis"][0].get("max_workers", max_workers)

    # ── Crear carpetas de salida ──────────────────────────────────────────────
    output_dirs = {
        "temp":                  os.path.join(output_dir, "temp"),
        "derrumbado":            os.path.join(output_dir, "derrumbado"),
        "posiblemente_afectado": os.path.join(output_dir, "posiblemente_afectado"),
        "no_afectado":           os.path.join(output_dir, "no_afectado"),
        "revision_humana":       os.path.join(output_dir, "revision_humana"),
    }
    for d in output_dirs.values():
        os.makedirs(d, exist_ok=True)

    csv_path       = os.path.join(output_dir, "reporte_infraestructura.csv")
    costos_path    = os.path.join(output_dir, "costos_procesamiento.txt")
    tiles_log_path = os.path.join(output_dir, "tiles_procesados.json")

    # ── Encabezado ────────────────────────────────────────────────────────────
    print("=" * 65)
    print("  SIEI – Sistema de Identificación de Estado de Infraestructura")
    print("=" * 65)
    print(f"  Mosaico  : {os.path.basename(tif_path)}")
    print(f"  Teselas  : {tile_size_m}m  |  Solape: {overlap_m}m")
    models_str = ", ".join(list(set(c.get("model", "N/A") for c in cfg["_valid_apis"])))
    print(f"  Modelos  : {models_str} ({len(cfg['_valid_apis'])} API(s) configurada(s))")
    print(f"  Modo     : {'COMPLETO (--full)' if run_full else 'PRUEBA (15 tiles)'}")
    print(f"  Verificación: {verif_cfg.get('modo', 'dos_pasos')}")
    print("=" * 65)

    # ── Cargar costo acumulado previo ─────────────────────────────────────────
    cumulative_cost = 0.0
    if os.path.exists(costos_path):
        try:
            with open(costos_path, "r", encoding="utf-8") as f:
                for line in reversed(f.readlines()):
                    m = re.search(r"Costo Acumulado = \$([0-9.]+)", line)
                    if m:
                        cumulative_cost = float(m.group(1))
                        break
        except Exception:
            pass
    else:
        with open(costos_path, "w", encoding="utf-8") as f:
            f.write("=== SIEI – LOG DE COSTOS DE PROCESAMIENTO ===\n")
            f.write(f"Inicio: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n")

    # ── Cargar edificaciones previas (reanudación) ────────────────────────────
    global_buildings = []
    if os.path.exists(csv_path):
        try:
            df_old = pd.read_csv(csv_path)
            for _, row in df_old.iterrows():
                global_buildings.append({
                    "id_infraestructura": row["id_infraestructura"],
                    "tipo":      row["tipo"],
                    "estado":    row["estado"],
                    "confianza": row["confianza"],
                    "lon_wgs84": row["lon_wgs84"],
                    "lat_wgs84": row["lat_wgs84"],
                    "explicacion": row.get("explicacion", ""),
                    "tile_row":  int(row.get("tile_row", -1)),
                    "tile_col":  int(row.get("tile_col", -1)),
                    "x_regven":  row.get("x_regven", 0.0),
                    "y_regven":  row.get("y_regven", 0.0),
                })
            print(f"\nReanudando: {len(global_buildings)} edificaciones cargadas del CSV previo.")
        except Exception as e:
            print(f"[Warning] No se pudo cargar CSV anterior: {e}")

    # ── Calcular grid ─────────────────────────────────────────────────────────
    with rasterio.open(tif_path) as src:
        bounds = src.bounds
        h, w   = src.height, src.width

    step_lon, step_lat, tile_size_lon, tile_size_lat, cols, rows = tiling.compute_grid(
        bounds, tile_size_m, overlap_m
    )

    print(f"\nMosaico: {w}x{h} px")
    print(f"Grid: {cols} columnas x {rows} filas = {cols * rows} tiles potenciales")

    # ── Detectar tiles activos ────────────────────────────────────────────────
    active_tiles = tiling.find_active_tiles(
        tif_path, bounds, step_lon, step_lat,
        tile_size_lon, tile_size_lat, cols, rows,
        min_valid_coverage=min_valid_coverage,
    )
    print(f"Tiles activos (>={min_valid_coverage*100:.0f}% datos validos): "
          f"{len(active_tiles)} / {cols * rows}")

    # ── Cargar tiles ya procesados ────────────────────────────────────────────
    processed_set, processed_list = tiling.load_processed_tiles(tiles_log_path)

    tiles_to_process = [t for t in active_tiles if (t[0], t[1]) not in processed_set]

    if cli_coords:
        try:
            lat_target, lon_target = map(float, cli_coords.split(","))
            found_tile = None
            for t in active_tiles:
                r, c, lon_min, lat_min, lon_max, lat_max = t
                if lon_min <= lon_target <= lon_max and lat_min <= lat_target <= lat_max:
                    found_tile = t
                    break
            if not found_tile:
                # Buscar el tile activo más cercano
                min_dist = float("inf")
                for t in active_tiles:
                    r, c, lon_min, lat_min, lon_max, lat_max = t
                    tile_lon_mid = (lon_min + lon_max) / 2.0
                    tile_lat_mid = (lat_min + lat_max) / 2.0
                    dist = (tile_lon_mid - lon_target)**2 + (tile_lat_mid - lat_target)**2
                    if dist < min_dist:
                        min_dist = dist
                        found_tile = t
            if found_tile:
                center_r, center_c = found_tile[0], found_tile[1]
                print(f"\n[Modo Coordenadas] Encontrado tile central (Fila {center_r}, Columna {center_c}) para {cli_coords}")
                
                # Ordenar todos los active_tiles por distancia cuadrática en grid al tile central
                active_tiles_sorted = sorted(
                    active_tiles,
                    key=lambda t: (t[0] - center_r)**2 + (t[1] - center_c)**2
                )
                
                # Tomar los 30 más cercanos
                tiles_to_process = active_tiles_sorted[:30]
                print(f"[Modo Coordenadas] Seleccionados los {len(tiles_to_process)} tiles activos más cercanos alrededor de Fila {center_r}, Col {center_c}")
                
                # Forzar reprocesamiento si ya existían en el conjunto de procesados
                for tile in tiles_to_process:
                    if (tile[0], tile[1]) in processed_set:
                        processed_set.remove((tile[0], tile[1]))
                        processed_list = [p for p in processed_list if not (p[0] == tile[0] and p[1] == tile[1])]
            else:
                print(f"\n[ERROR] No se encontró ningún tile activo para las coordenadas {cli_coords}")
                sys.exit(1)
        except Exception as e:
            print(f"[ERROR] Error al procesar --coords: {e}")
            sys.exit(1)

    # Reconstruir geometrías de tiles ya procesados
    all_processed_tiles = [
        (t[0], t[1], *tiling.get_tile_bounds(
            t[0], t[1], bounds, step_lon, step_lat, tile_size_lon, tile_size_lat
        ))
        for t in processed_list
    ]

    print(f"Tiles pendientes en esta ejecución: {len(tiles_to_process)}")

    # ── Si todo está procesado, solo generar outputs finales ──────────────────
    if not tiles_to_process:
        print("\nTodos los tiles ya procesados. Generando outputs finales...")
        if generate_crops:
            generate_focused_crops(global_buildings, tif_path, ref_mosaico_path, output_dirs)
        database.save_all(global_buildings, all_processed_tiles, output_dir,
                          step_lon, step_lat)
        reports.generate_summary(global_buildings, all_processed_tiles, output_dir,
                                 tif_path, tile_size_m, cumulative_cost)
        return

    # ── Modo prueba: limitar a 30 tiles del centro en forma de cuadro 2D ──────
    MAX_TEST_TILES = 30
    if not run_full and len(tiles_to_process) > MAX_TEST_TILES:
        print(f"\n[Modo prueba] Procesando {MAX_TEST_TILES} tiles de muestra del centro del mosaico en formato cuadricula 2D.")
        print("Para procesar el mosaico completo: python run_analysis.py --full")
        
        mid_r = rows // 2
        mid_c = cols // 2
        
        r_half = 3
        c_half = 3
        grid_tiles = []
        for t in tiles_to_process:
            tr, tc = t[0], t[1]
            if (mid_r - r_half) <= tr < (mid_r + r_half) and (mid_c - c_half) <= tc < (mid_c + c_half):
                grid_tiles.append(t)
                
        while len(grid_tiles) < MAX_TEST_TILES and (r_half < rows or c_half < cols):
            r_half += 1
            c_half += 1
            grid_tiles = []
            for t in tiles_to_process:
                tr, tc = t[0], t[1]
                if (mid_r - r_half) <= tr < (mid_r + r_half) and (mid_c - c_half) <= tc < (mid_c + c_half):
                    grid_tiles.append(t)
                    
        tiles_to_process = grid_tiles[:MAX_TEST_TILES]

    # ── Procesamiento paralelo ────────────────────────────────────────────────
    print(f"\nIniciando procesamiento de {len(tiles_to_process)} tiles "
          f"con {max_workers} hilos paralelos...\n")

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                process_tile, t, bounds, step_lon, step_lat, tile_size_lon, tile_size_lat, cols, rows,
                tif_path, ref_mosaico_path, output_dirs["temp"], api_cfg, prompt, prompt_verificacion, verif_cfg, cfg
            ): t
            for t in tiles_to_process
        }

        # Notificar inicio de procesamiento en Telegram
        total_tiles = len(tiles_to_process)
        mosaico_name = os.path.basename(tif_path).replace(".tif", "").replace("MOSAICO_", "").replace("Mosaico_", "")
        send_telegram_message(cfg, f"🚀 <b>SIEI - {mosaico_name}:</b> Iniciando procesamiento de <b>{total_tiles}</b> tiles con 32 hilos en paralelo.")

        completed_tiles_count = 0
        notify_interval = cfg.get("telegram", {}).get("notify_every_tiles", 15)

        for future in tqdm(as_completed(futures), total=len(futures), desc="Tiles"):
            tile_id, tile_info, eval_res, usage, error = future.result()
            r, c, lon_min, lat_min, lon_max, lat_max = tile_info

            if error:
                print(f"\n  [{tile_id}] [Warning] {error}")
                continue

            # Registrar tile como procesado (solo si no hubo error)
            processed_list.append([r, c])
            all_processed_tiles.append((r, c, lon_min, lat_min, lon_max, lat_max))
            tiling.save_processed_tiles(tiles_log_path, processed_list)

            detections = eval_res.get("infraestructuras", [])
            added = database.add_detections(
                global_buildings, detections, r, c,
                lon_min, lat_min, lon_max, lat_max,
                skip_dedup=False
            )
            print(f"\n  [{tile_id}] {len(detections)} detecciones -> {added} nuevas")

            # Calcular y registrar costo
            cost = vision.estimate_cost(usage)
            cumulative_cost += cost
            p_tok = usage.get("prompt_tokens", 0)
            c_tok = usage.get("completion_tokens", 0)

            with open(costos_path, "a", encoding="utf-8") as f:
                f.write(
                    f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                    f"Tile {tile_id}: "
                    f"Prompt={p_tok} tok, Completion={c_tok} tok, "
                    f"Costo Query=${cost:.6f}, "
                    f"Costo Acumulado=${cumulative_cost:.6f}\n"
                )

            # Guardado incremental tras cada tile
            database.save_all(global_buildings, all_processed_tiles, output_dir,
                              step_lon, step_lat)

            # Notificar progreso de lotes a Telegram
            completed_tiles_count += 1
            if completed_tiles_count % notify_interval == 0 or completed_tiles_count == total_tiles:
                percentage = (completed_tiles_count / total_tiles) * 100
                prog_msg = (
                    f"📊 <b>SIEI - Progreso {mosaico_name}:</b>\n"
                    f"• Tiles procesados: {completed_tiles_count} / {total_tiles}\n"
                    f"• Progreso: {percentage:.1f}%\n"
                    f"• Detecciones totales: {len(global_buildings)}\n"
                    f"• Costo acumulado estimado: ${cumulative_cost:.4f} USD"
                )
                send_telegram_message(cfg, prog_msg)

    # ── Post-procesamiento final ──────────────────────────────────────────────
    print("\nDone: Procesamiento de tiles completado.")
    if generate_crops:
        generate_focused_crops(global_buildings, tif_path, ref_mosaico_path, output_dirs)
    database.save_all(global_buildings, all_processed_tiles, output_dir,
                      step_lon, step_lat)
    report_path = reports.generate_summary(
        global_buildings, all_processed_tiles, output_dir,
        tif_path, tile_size_m, cumulative_cost
    )

    # Notificación de finalización exitosa en Telegram
    success_msg = (
        f"✅ <b>SIEI - ¡Análisis de {mosaico_name} Finalizado con Éxito!</b>\n"
        f"• Edificaciones detectadas: <b>{len(global_buildings)}</b>\n"
        f"• Costo total estimado: <b>${cumulative_cost:.4f} USD</b>\n"
        f"• Carpeta de resultados: <code>{output_dir}</code>"
    )
    send_telegram_message(cfg, success_msg)

    print("\n" + "=" * 65)
    print("  SIEI - Analisis completado")
    print("=" * 65)
    print(f"  Edificaciones detectadas : {len(global_buildings)}")
    print(f"  Costo total estimado     : ${cumulative_cost:.4f} USD")
    print(f"  Resultados en           : {output_dir}")
    print(f"  Resumen ejecutivo       : {report_path}")
    print("=" * 65)


if __name__ == "__main__":
    main()
