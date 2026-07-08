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
import pandas as pd
import rasterio
from tqdm import tqdm
from concurrent.futures import ThreadPoolExecutor, as_completed

# Módulos SIEI
from core import tiling, imagery, vision, database, reports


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

    # Validar que la API key no sea el valor por defecto
    api_key = cfg.get("api", {}).get("key", "")
    if not api_key or api_key == "sk-tu-api-key-aqui":
        print("[ERROR] Debes configurar tu API key en config.yaml antes de ejecutar.")
        sys.exit(1)

    return cfg


def resolve_tif_path(cfg, config_dir):
    """
    Resuelve la ruta al .tif.
    Si es relativa, la busca en el directorio del config.yaml.
    Si solo se indica un nombre, busca también en el directorio actual.
    """
    tif_raw = cfg.get("tif_path", "")

    if os.path.isabs(tif_raw) and os.path.exists(tif_raw):
        return tif_raw

    # Ruta relativa al directorio del config
    candidate = os.path.join(config_dir, tif_raw)
    if os.path.exists(candidate):
        return os.path.abspath(candidate)

    # Ruta relativa al directorio actual
    if os.path.exists(tif_raw):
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


# =============================================================================
# Función de procesamiento de un tile (ejecutada en paralelo)
# =============================================================================

def process_tile(tile_info, bounds, step_lon, step_lat, tile_size_lon, tile_size_lat, cols, rows,
                 tif_path, temp_dir, api_cfg, prompt, prompt_verificacion, verif_cfg):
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

    # Generar imágenes 3x3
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
        eval_res, usage, error = vision.call_vision_model(
            ref_3x3_b64, post_3x3_b64, prompt, api_cfg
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
        eval_res, usage, error = vision.call_vision_model(
            ref_3x3_b64, post_3x3_b64, prompt_verificacion, api_cfg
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
            
            # Recortar la de dron (después) de forma local desde el mosaico TIF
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

            eval_res_f, usage_f, error_f = vision.call_vision_model(
                ref_focus_b64, post_focus_b64, prompt, api_cfg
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

def generate_focused_crops(global_buildings, tif_path, output_dirs):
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
            tif_path, blon, blat,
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

    # ── Carga de configuración ────────────────────────────────────────────────
    config_dir = os.path.dirname(os.path.abspath(config_path))
    cfg = load_config(config_path)
    
    if cli_tif:
        cfg["tif_path"] = cli_tif
    if cli_key:
        if "api" not in cfg:
            cfg["api"] = {}
        cfg["api"]["key"] = cli_key

    tif_path   = resolve_tif_path(cfg, config_dir)
    output_dir = cfg.get("output_dir", "resultados")
    if not os.path.isabs(output_dir):
        output_dir = os.path.join(config_dir, output_dir)

    tile_cfg = cfg.get("tiling", {})
    tile_size_m        = tile_cfg.get("tile_size_meters", 50)
    overlap_m          = tile_cfg.get("overlap_meters", 10)
    min_valid_coverage = tile_cfg.get("min_valid_coverage", 0.70)
    img_size           = tile_cfg.get("image_size_px", 512)

    api_cfg = cfg.get("api", {})
    prompt  = cfg.get("prompt", "")
    prompt_verificacion = cfg.get("prompt_verificacion", "")
    verif_cfg = cfg.get("verificacion", {})
    max_workers = api_cfg.get("max_workers", 8)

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
    print(f"  Modelo   : {api_cfg.get('model', 'N/A')}")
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
            generate_focused_crops(global_buildings, tif_path, output_dirs)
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
                tif_path, output_dirs["temp"], api_cfg, prompt, prompt_verificacion, verif_cfg
            ): t
            for t in tiles_to_process
        }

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

    # ── Post-procesamiento final ──────────────────────────────────────────────
    print("\nDone: Procesamiento de tiles completado.")
    if generate_crops:
        generate_focused_crops(global_buildings, tif_path, output_dirs)
    database.save_all(global_buildings, all_processed_tiles, output_dir,
                      step_lon, step_lat)
    report_path = reports.generate_summary(
        global_buildings, all_processed_tiles, output_dir,
        tif_path, tile_size_m, cumulative_cost
    )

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
