"""
core/tiling.py
SIEI – Generación del grid de teselas y detección de tiles activos.

Responsabilidades:
  - Calcular el grid de teselas en WGS84 a partir del bounding box del .tif
  - Filtrar tiles que tienen suficiente cobertura de datos válidos del mosaico
  - Cargar/guardar el log de tiles ya procesados (para reanudar ejecuciones)
"""

import math
import json
import os
import numpy as np
import rasterio


def compute_grid(bounds, tile_size_m, overlap_m):
    """
    Calcula el grid de teselas en coordenadas WGS84.

    Convierte metros a grados usando la latitud media del mosaico.
    Devuelve (step_lon, step_lat, tile_size_lon, tile_size_lat, cols, rows).
    """
    lat_avg = (bounds.bottom + bounds.top) / 2.0

    tile_size_lat = tile_size_m / 111000.0
    tile_size_lon = tile_size_m / (111000.0 * math.cos(math.radians(lat_avg)))

    overlap_lat = overlap_m / 111000.0
    overlap_lon = overlap_m / (111000.0 * math.cos(math.radians(lat_avg)))

    step_lat = tile_size_lat - overlap_lat
    step_lon = tile_size_lon - overlap_lon

    cols = math.ceil((bounds.right - bounds.left - overlap_lon) / step_lon)
    rows = math.ceil((bounds.top - bounds.bottom - overlap_lat) / step_lat)

    return step_lon, step_lat, tile_size_lon, tile_size_lat, cols, rows


def get_tile_bounds(r, c, bounds, step_lon, step_lat, tile_size_lon, tile_size_lat):
    """Devuelve (lon_min, lat_min, lon_max, lat_max) para la tesela (r, c)."""
    lon_min = bounds.left + c * step_lon
    lon_max = lon_min + tile_size_lon
    lat_min = bounds.bottom + r * step_lat
    lat_max = lat_min + tile_size_lat
    return lon_min, lat_min, lon_max, lat_max


def get_core_bounds(r, c, bounds, step_lon, step_lat, tile_size_lon, tile_size_lat, cols, rows):
    """
    Devuelve los límites del rectángulo núcleo (exclusivo) de la tesela (r, c).
    Asegura que la unión de todos los núcleos cubra todo el mosaico sin solapes ni huecos.
    """
    lon_min, lat_min, lon_max, lat_max = get_tile_bounds(
        r, c, bounds, step_lon, step_lat, tile_size_lon, tile_size_lat
    )

    overlap_lon = tile_size_lon - step_lon
    overlap_lat = tile_size_lat - step_lat

    # Ajuste longitudinal: si c > 0 tiene vecino izquierdo, si c < cols - 1 tiene vecino derecho
    core_lon_min = lon_min + (overlap_lon / 2.0 if c > 0 else 0.0)
    core_lon_max = lon_max - (overlap_lon / 2.0 if c < cols - 1 else 0.0)

    # Ajuste latitudinal: si r > 0 tiene vecino inferior, si r < rows - 1 tiene vecino superior
    core_lat_min = lat_min + (overlap_lat / 2.0 if r > 0 else 0.0)
    core_lat_max = lat_max - (overlap_lat / 2.0 if r < rows - 1 else 0.0)

    return core_lon_min, core_lat_min, core_lon_max, core_lat_max


def find_active_tiles(tif_path, bounds, step_lon, step_lat,
                      tile_size_lon, tile_size_lat, cols, rows,
                      min_valid_coverage=0.70):
    """
    Analiza el mosaico a baja resolución para determinar qué tiles
    tienen datos reales suficientes (evita procesar bordes vacíos).

    Retorna lista de tuplas: (r, c, lon_min, lat_min, lon_max, lat_max)
    """
    print("Analizando tiles activos en el mosaico...")
    active_tiles = []

    # Leer la máscara a 1/50 de resolución para velocidad
    SCALE = 50
    with rasterio.open(tif_path) as src:
        mask = src.read_masks(1, out_shape=(src.height // SCALE, src.width // SCALE))
        mask_transform = src.transform * src.transform.scale(SCALE, SCALE)

    inv_trans = ~mask_transform

    for r in range(rows):
        lat_min = bounds.bottom + r * step_lat
        lat_max = lat_min + tile_size_lat
        for c in range(cols):
            lon_min = bounds.left + c * step_lon
            lon_max = lon_min + tile_size_lon

            # Convertir bounds del tile a píxeles del mask
            px_min, py_max = inv_trans * (lon_min, lat_min)
            px_max, py_min = inv_trans * (lon_max, lat_max)

            px_min_idx = max(0, int(math.floor(px_min)))
            px_max_idx = min(mask.shape[1], int(math.ceil(px_max)))
            py_min_idx = max(0, int(math.floor(py_min)))
            py_max_idx = min(mask.shape[0], int(math.ceil(py_max)))

            if px_max_idx > px_min_idx and py_max_idx > py_min_idx:
                sub_mask = mask[py_min_idx:py_max_idx, px_min_idx:px_max_idx]
                if np.any(sub_mask > 0):
                    valid_ratio = np.count_nonzero(sub_mask) / sub_mask.size
                    if valid_ratio >= min_valid_coverage:
                        active_tiles.append((r, c, lon_min, lat_min, lon_max, lat_max))

    return active_tiles


def load_processed_tiles(tiles_log_path):
    """
    Carga el log de tiles ya procesados desde disco.
    Devuelve (set de (r,c), lista de [r,c]).
    """
    processed_set = set()
    processed_list = []

    if os.path.exists(tiles_log_path):
        try:
            with open(tiles_log_path, "r") as f:
                processed_list = json.load(f)
                for t in processed_list:
                    processed_set.add((t[0], t[1]))
            print(f"Reanudando: {len(processed_list)} tiles ya procesados anteriormente.")
        except Exception as e:
            print(f"[Warning] No se pudo leer el log de tiles: {e}")

    return processed_set, processed_list


def save_processed_tiles(tiles_log_path, processed_list):
    """Persiste el log de tiles procesados en disco."""
    with open(tiles_log_path, "w") as f:
        json.dump(processed_list, f)
