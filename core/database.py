"""
core/database.py
SIEI – Persistencia de resultados.

Responsabilidades:
  - Agregar detecciones al registro global con deduplicación por distancia
  - Guardar CSV incremental de todas las edificaciones detectadas
  - Guardar GeoJSON de puntos (una feature por edificación)
  - Guardar GeoJSON de cuadrículas (una feature por tesela procesada)
  - Reproyectar coordenadas a EPSG:2202 (REGVEN) para uso local en Venezuela
"""

import math
import os
import pandas as pd
import geopandas as gpd
from shapely.geometry import Point, box


# ---------------------------------------------------------------------------
# Deduplicación
# ---------------------------------------------------------------------------

DEDUP_DISTANCE_M = 10.0  # Umbral de distancia equilibrado para considerar misma edificación


def _distance_meters(lon1, lat1, lon2, lat2):
    """Distancia aproximada en metros entre dos puntos WGS84."""
    lat_avg = math.radians((lat1 + lat2) / 2.0)
    dx = (lon1 - lon2) * 111000.0 * math.cos(lat_avg)
    dy = (lat1 - lat2) * 111000.0
    return math.sqrt(dx**2 + dy**2)


def add_detections(global_buildings, detections, tile_row, tile_col,
                   lon_min, lat_min, lon_max, lat_max, skip_dedup=False):
    """
    Agrega las detecciones de un tile al registro global,
    aplicando deduplicación: si ya existe una edificación a menos de
    DEDUP_DISTANCE_M metros, se actualiza solo si la nueva tiene mayor confianza.
    Si skip_dedup es True, se agrega de forma directa sin deduplicar por distancia.

    Retorna la cantidad de edificaciones nuevas agregadas.
    """
    added = 0
    
    # Construir índice de rejilla espacial para los edificios existentes
    lat_avg = (lat_min + lat_max) / 2.0
    bucket_size_lat = 20.0 / 111000.0
    cos_lat = math.cos(math.radians(lat_avg))
    bucket_size_lon = 20.0 / (111000.0 * cos_lat) if cos_lat > 0 else 20.0 / 111000.0

    grid = {}
    for b in global_buildings:
        bx = int(b["lon_wgs84"] / bucket_size_lon)
        by = int(b["lat_wgs84"] / bucket_size_lat)
        grid.setdefault((bx, by), []).append(b)

    for d in detections:
        tipo   = d.get("tipo", "otro")
        estado = d.get("estado", "revision humana")
        x_pct  = d.get("x", 50.0)
        y_pct  = d.get("y", 50.0)
        conf   = d.get("confianza", 0.5)
        exp    = d.get("explicacion", "")

        # Convertir porcentaje de posición en imagen a coordenadas WGS84
        blon = lon_min + (x_pct / 100.0) * (lon_max - lon_min)
        blat = lat_max - (y_pct / 100.0) * (lat_max - lat_min)

        duplicate_found = False
        if not skip_dedup:
            # Calcular celda de la rejilla para la nueva posición
            bx = int(blon / bucket_size_lon)
            by = int(blat / bucket_size_lat)
            
            # Buscar candidatos en la celda y sus 8 vecinas
            candidates = []
            for dx in [-1, 0, 1]:
                for dy in [-1, 0, 1]:
                    candidates.extend(grid.get((bx + dx, by + dy), []))

            # Buscar duplicado cercano
            for existing in candidates:
                dist = _distance_meters(
                    existing["lon_wgs84"], existing["lat_wgs84"], blon, blat
                )
                if dist < DEDUP_DISTANCE_M:
                    duplicate_found = True
                    # Actualizar si la nueva detección tiene mayor confianza
                    if conf > existing["confianza"]:
                        existing.update({
                            "tipo": tipo, "estado": estado, "confianza": conf,
                            "lon_wgs84": blon, "lat_wgs84": blat,
                            "explicacion": exp,
                            "tile_row": tile_row, "tile_col": tile_col,
                        })
                    break

        if not duplicate_found:
            new_id = f"INF_{len(global_buildings) + 1:04d}"
            new_b = {
                "id_infraestructura": new_id,
                "tipo":   tipo,
                "estado": estado,
                "confianza": conf,
                "lon_wgs84": blon,
                "lat_wgs84": blat,
                "explicacion": exp,
                "tile_row": tile_row,
                "tile_col": tile_col,
                "x_regven": 0.0,
                "y_regven": 0.0,
            }
            global_buildings.append(new_b)
            # Agregar al índice de rejilla en caliente
            bx = int(blon / bucket_size_lon)
            by = int(blat / bucket_size_lat)
            grid.setdefault((bx, by), []).append(new_b)
            added += 1

    return added


# ---------------------------------------------------------------------------
# Guardado de resultados
# ---------------------------------------------------------------------------

def save_all(global_buildings, processed_tiles, out_dir,
             step_lon, step_lat):
    """
    Guarda todos los outputs en disco:
      - reporte_infraestructura.csv      (tabla completa de edificaciones)
      - reporte_infraestructura.geojson  (puntos, una feature por edificación)
      - reporte_cuadriculas.geojson      (polígonos del grid, una feature por tesela)
    """
    csv_path = os.path.join(out_dir, "reporte_infraestructura.csv")
    _save_points(global_buildings, csv_path, out_dir)
    _save_grid(global_buildings, processed_tiles, out_dir, step_lon, step_lat)


def _save_points(global_buildings, csv_path, out_dir):
    """Guarda CSV + GeoJSON de puntos de edificaciones."""
    columns = [
        "id_infraestructura", "tipo", "estado", "confianza",
        "lon_wgs84", "lat_wgs84", "explicacion",
        "tile_row", "tile_col", "x_regven", "y_regven",
    ]

    if global_buildings:
        df = pd.DataFrame(global_buildings)

        # Reproyectar a REGVEN (EPSG:2202) para coordenadas locales venezolanas
        pts = [Point(lon, lat) for lon, lat in zip(df["lon_wgs84"], df["lat_wgs84"])]
        gdf = gpd.GeoDataFrame(df, geometry=pts, crs="EPSG:4326")
        try:
            gdf_regven = gdf.to_crs("EPSG:2202")
            df["x_regven"] = gdf_regven.geometry.x
            df["y_regven"] = gdf_regven.geometry.y
        except Exception as e:
            print(f"[Warning] No se pudo reproyectar a REGVEN: {e}")

        # Añadir etiqueta amigable para QGIS
        df["label"] = df["id_infraestructura"] + " - " + df["estado"]

        try:
            df.to_csv(csv_path, index=False, encoding="utf-8")
        except Exception as e:
            print(f"[Warning] No se pudo escribir CSV: {e}")

        try:
            pts_final = [Point(lon, lat) for lon, lat in zip(df["lon_wgs84"], df["lat_wgs84"])]
            gdf_final = gpd.GeoDataFrame(df, geometry=pts_final, crs="EPSG:4326")
            gdf_final.to_file(
                os.path.join(out_dir, "reporte_infraestructura.geojson"),
                driver="GeoJSON"
            )
        except Exception as e:
            print(f"[Warning] No se pudo escribir GeoJSON de puntos: {e}")

    else:
        # Archivos vacíos para que los outputs siempre existan
        try:
            pd.DataFrame(columns=columns).to_csv(csv_path, index=False)
        except Exception:
            pass
        try:
            gpd.GeoDataFrame(geometry=[], crs="EPSG:4326").to_file(
                os.path.join(out_dir, "reporte_infraestructura.geojson"),
                driver="GeoJSON"
            )
        except Exception:
            pass


def _save_grid(global_buildings, processed_tiles, out_dir, step_lon, step_lat):
    """Guarda GeoJSON de la cuadrícula con estadísticas por tesela."""
    if not processed_tiles:
        return

    tile_features = []
    for tile in processed_tiles:
        r, c, lon_min, lat_min, lon_max, lat_max = tile
        tile_geom = box(lon_min, lat_min, lon_min + step_lon, lat_min + step_lat)

        tile_builds = [b for b in global_buildings
                       if b["tile_row"] == r and b["tile_col"] == c]

        cnt_derrumbado = sum(1 for b in tile_builds
                             if b["estado"].lower().strip() == "derrumbado")
        cnt_afectado   = sum(1 for b in tile_builds
                             if b["estado"].lower().strip() == "posiblemente afectado")
        cnt_no_afect   = sum(1 for b in tile_builds
                             if b["estado"].lower().strip() == "no afectado")
        cnt_revision   = sum(1 for b in tile_builds
                             if b["estado"].lower().strip() == "revision humana")

        if cnt_derrumbado > 0:
            estado_max = "derrumbado"
        elif cnt_afectado > 0:
            estado_max = "posiblemente afectado"
        elif cnt_revision > 0:
            estado_max = "revision humana"
        elif cnt_no_afect > 0:
            estado_max = "no afectado"
        else:
            estado_max = "sin edificaciones"

        tile_features.append({
            "tile_id":         f"R{r:02d}_C{c:02d}",
            "row":             r,
            "col":             c,
            "total_edificios": len(tile_builds),
            "derrumbados":     cnt_derrumbado,
            "afectados":       cnt_afectado,
            "no_afectados":    cnt_no_afect,
            "revision_humana": cnt_revision,
            "estado_maximo":   estado_max,
            "geometry":        tile_geom,
        })

    try:
        gdf_tiles = gpd.GeoDataFrame(tile_features, crs="EPSG:4326")
        gdf_tiles.to_file(
            os.path.join(out_dir, "reporte_cuadriculas.geojson"),
            driver="GeoJSON"
        )
    except Exception as e:
        print(f"[Warning] No se pudo escribir GeoJSON de cuadrículas: {e}")
