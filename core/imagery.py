"""
core/imagery.py
SIEI – Generación de imágenes para cada tesela.

Responsabilidades:
  - Descargar el recorte de referencia PRE-EVENTO desde ESRI/ArcGIS (via contextily)
  - Recortar el mosaico drone POST-EVENTO en coordenadas WGS84 nativas
  - Normalizar las bandas del raster para visualización correcta
  - Codificar las imágenes a base64 para enviarlas al modelo de visión
"""

import os
import io
import base64
import math
import numpy as np
import geopandas as gpd
import rasterio
import contextily as ctx
from rasterio.mask import mask as rasterio_mask
from shapely.geometry import box
from PIL import Image


# ---------------------------------------------------------------------------
# Imagen de referencia PRE-EVENTO (descargada de ESRI World Imagery)
# ---------------------------------------------------------------------------

def download_esri_reference(lon_min, lat_min, lon_max, lat_max,
                             output_path, target_size=(512, 512)):
    """
    Descarga un recorte de imagen satelital de referencia (ESRI World Imagery)
    para las coordenadas WGS84 dadas, y lo guarda como PNG.

    Intenta también OpenStreetMap como fallback si ESRI falla.
    Retorna True si tuvo éxito, False si falló.
    """
    # Convertir bbox WGS84 → Web Mercator para recorte preciso
    gdf_wgs84 = gpd.GeoDataFrame(
        geometry=[box(lon_min, lat_min, lon_max, lat_max)],
        crs="EPSG:4326"
    )
    gdf_3857 = gdf_wgs84.to_crs("EPSG:3857")
    tile_3857_xmin, tile_3857_ymin, tile_3857_xmax, tile_3857_ymax = gdf_3857.total_bounds

    providers = [
        ("https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}", "Google Satellite"),
        (ctx.providers.Esri.WorldImagery, "ESRI World Imagery"),
        (ctx.providers.OpenStreetMap.Mapnik, "OpenStreetMap"),
    ]

    for provider, name in providers:
        for zoom in [19, 18, 17]:
            try:
                img, ext = ctx.bounds2img(
                    lon_min, lat_min, lon_max, lat_max,
                    zoom=zoom,
                    source=provider,
                    ll=True  # coordenadas de entrada en WGS84
                )
                img_rgb = img[:, :, :3]

                # Recorte preciso al bbox solicitado (en Web Mercator)
                ext_xmin, ext_xmax, ext_ymin, ext_ymax = ext
                h, w = img_rgb.shape[:2]
                scale_x = (ext_xmax - ext_xmin) / w
                scale_y = (ext_ymax - ext_ymin) / h

                px_left   = max(0, int((tile_3857_xmin - ext_xmin) / scale_x))
                px_right  = min(w, int((tile_3857_xmax - ext_xmin) / scale_x))
                px_top    = max(0, int((ext_ymax - tile_3857_ymax) / scale_y))
                px_bottom = min(h, int((ext_ymax - tile_3857_ymin) / scale_y))

                cropped = img_rgb[px_top:px_bottom, px_left:px_right]
                if cropped.size == 0:
                    continue

                pil_img = Image.fromarray(cropped.astype(np.uint8))
                pil_img = pil_img.resize(target_size, Image.Resampling.LANCZOS)
                pil_img.save(output_path)
                return True

            except Exception:
                continue

    return False


# ---------------------------------------------------------------------------
# Recorte del mosaico drone POST-EVENTO
# ---------------------------------------------------------------------------

def _normalize_band(band):
    """Estira el histograma de una banda al rango 0-255 usando percentil 2-98."""
    p2, p98 = np.nanpercentile(band, [2, 98])
    if p98 > p2:
        return np.clip((band - p2) / (p98 - p2) * 255.0, 0, 255).astype(np.uint8)
    return np.zeros_like(band, dtype=np.uint8)


def crop_drone_tile(tif_path, lon_min, lat_min, lon_max, lat_max,
                    output_path, target_size=(512, 512)):
    """
    Recorta el mosaico drone en coordenadas WGS84 nativas y lo guarda como PNG.

    Normaliza las bandas para máxima legibilidad visual.
    Retorna True si tuvo éxito, False si el tile no tiene datos.
    """
    tile_geom = box(lon_min, lat_min, lon_max, lat_max)

    with rasterio.open(tif_path) as src:
        try:
            out_image, _ = rasterio_mask(src, [tile_geom], crop=True)
        except ValueError:
            return False  # tile fuera del raster

        if src.count >= 3:
            # Imagen multiespectral: usar primeras 3 bandas como RGB
            r = _normalize_band(np.nan_to_num(out_image[0], nan=0.0))
            g = _normalize_band(np.nan_to_num(out_image[1], nan=0.0))
            b = _normalize_band(np.nan_to_num(out_image[2], nan=0.0))
            img_arr = np.stack([r, g, b], axis=-1)
        else:
            # Imagen de una sola banda: replicar a escala de grises
            band = np.nan_to_num(out_image[0], nan=0.0)
            if band.size == 0 or (band == 0).all():
                return False
            norm = _normalize_band(band)
            img_arr = np.stack([norm, norm, norm], axis=-1)

    if img_arr.size == 0 or img_arr.max() == 0:
        return False

    pil_img = Image.fromarray(img_arr, mode="RGB")
    pil_img = pil_img.resize(target_size, Image.Resampling.LANCZOS)
    pil_img.save(output_path)
    return True


# ---------------------------------------------------------------------------
# Codificación base64
# ---------------------------------------------------------------------------

def encode_image_base64(img_path):
    """Lee una imagen PNG desde disco y la devuelve como string base64."""
    with Image.open(img_path) as img:
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("utf-8")


# ---------------------------------------------------------------------------
# Recortes locales y enfocados por edificación
# ---------------------------------------------------------------------------

def crop_local_subimage(src_path, src_lon_min, src_lat_min, src_lon_max, src_lat_max,
                        dest_path, dest_lon_min, dest_lat_min, dest_lon_max, dest_lat_max,
                        target_size=(256, 256)):
    """
    Recorta una sub-imagen localmente a partir de una imagen de origen PNG
    y sus límites geográficos respectivos, sin realizar peticiones de red.
    """
    try:
        with Image.open(src_path) as img:
            w, h = img.size
            
            lon_w = src_lon_max - src_lon_min
            lat_h = src_lat_max - src_lat_min
            
            if lon_w == 0 or lat_h == 0:
                return False
                
            left = (dest_lon_min - src_lon_min) / lon_w * w
            right = (dest_lon_max - src_lon_min) / lon_w * w
            
            # En la imagen de origen, y=0 es arriba (src_lat_max), y=h es abajo (src_lat_min)
            top = (src_lat_max - dest_lat_max) / lat_h * h
            bottom = (src_lat_max - dest_lat_min) / lat_h * h
            
            # Limitar a los límites físicos de la imagen de origen
            left_px = max(0, min(w - 1, int(round(left))))
            right_px = max(0, min(w, int(round(right))))
            top_px = max(0, min(h - 1, int(round(top))))
            bottom_px = max(0, min(h, int(round(bottom))))
            
            if right_px <= left_px or bottom_px <= top_px:
                return False
                
            cropped = img.crop((left_px, top_px, right_px, bottom_px))
            resized = cropped.resize(target_size, Image.Resampling.LANCZOS)
            resized.save(dest_path)
            return True
    except Exception as e:
        print(f"[Warning] Error al recortar sub-imagen local: {e}")
        return False


def crop_focused_pair(tif_path, ref_mosaico_path, lon, lat, half_m=20,
                      ref_path=None, post_path=None, target_size=(256, 256)):
    """
    Genera un par de imágenes enfocadas (antes/después) centradas en una
    edificación detectada, con un buffer de half_m metros a cada lado.

    Usado al final del procesamiento para guardar el par visual de cada detección.
    """
    lat_avg = lat
    half_lat = half_m / 111000.0
    half_lon = half_m / (111000.0 * math.cos(math.radians(lat_avg)))

    b_lon_min = lon - half_lon
    b_lon_max = lon + half_lon
    b_lat_min = lat - half_lat
    b_lat_max = lat + half_lat

    ok_ref  = False
    ok_post = False

    if ref_path:
        if ref_mosaico_path and os.path.exists(ref_mosaico_path):
            ok_ref = crop_local_reference_tile(
                ref_mosaico_path, b_lon_min, b_lat_min, b_lon_max, b_lat_max,
                ref_path, target_size=target_size
            )
        else:
            ok_ref = download_esri_reference(
                b_lon_min, b_lat_min, b_lon_max, b_lat_max,
                ref_path, target_size=target_size
            )
    if post_path:
        ok_post = crop_drone_tile(
            tif_path, b_lon_min, b_lat_min, b_lon_max, b_lat_max,
            post_path, target_size=target_size
        )

    return ok_ref, ok_post


def download_full_reference_mosaico(bounds, output_path, max_zoom=19):
    """
    Descarga una imagen de satélite de referencia completa (ESRI World Imagery)
    para el bounding box del mosaico de dron a una resolución óptima.
    La guarda como un GeoTIFF georreferenciado local.
    """
    if os.path.exists(output_path):
        print(f"[Referencia ESRI] Reusando mosaico de referencia existente: {output_path}")
        return True

    lon_min, lat_min, lon_max, lat_max = bounds.left, bounds.bottom, bounds.right, bounds.top
    
    # Determinar el mejor zoom con un número razonable de teselas para evitar descargas gigantes
    selected_zoom = max_zoom
    for zoom in range(max_zoom, 12, -1):
        try:
            num_tiles = ctx.howmany(lon_min, lat_min, lon_max, lat_max, zoom, verbose=False, ll=True)
            if num_tiles <= 250:
                selected_zoom = zoom
                break
        except Exception:
            continue
            
    print(f"[Referencia Satélite] Descargando mosaico completo de satélite a zoom {selected_zoom}...")
    
    providers = [
        ("https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}", "Google Satellite"),
        (ctx.providers.Esri.WorldImagery, "ESRI World Imagery"),
        (ctx.providers.OpenStreetMap.Mapnik, "OpenStreetMap")
    ]
    
    for provider, name in providers:
        try:
            # Descargar y guardar directamente como GeoTIFF
            ctx.bounds2raster(
                lon_min, lat_min, lon_max, lat_max,
                output_path,
                zoom=selected_zoom,
                source=provider,
                ll=True
            )
            print(f"[Referencia ESRI] Mosaico de referencia guardado localmente: {output_path}")
            return True
        except Exception as e:
            print(f"[Warning] Error al descargar con {name} a zoom {selected_zoom}: {e}")
            continue
            
    return False


def crop_local_reference_tile(ref_tif_path, lon_min, lat_min, lon_max, lat_max,
                             output_path, target_size=(512, 512)):
    """
    Recorta la imagen de referencia previamente descargada localmente
    en coordenadas WGS84 y la guarda como PNG (sin normalizar bandas,
    preservando los colores originales).
    """
    with rasterio.open(ref_tif_path) as src:
        # Reproyectar el box si el CRS del raster no es EPSG:4326
        if src.crs and src.crs.to_epsg() != 4326:
            gdf_wgs84 = gpd.GeoDataFrame(geometry=[box(lon_min, lat_min, lon_max, lat_max)], crs="EPSG:4326")
            gdf_target = gdf_wgs84.to_crs(src.crs)
            tile_geom = gdf_target.geometry.iloc[0]
        else:
            tile_geom = box(lon_min, lat_min, lon_max, lat_max)

        try:
            out_image, _ = rasterio_mask(src, [tile_geom], crop=True)
        except ValueError:
            return False

        if out_image.shape[0] >= 3:
            # RGB original
            r = out_image[0]
            g = out_image[1]
            b = out_image[2]
            img_arr = np.stack([r, g, b], axis=-1)
        else:
            band = out_image[0]
            img_arr = np.stack([band, band, band], axis=-1)

    if img_arr.size == 0:
        return False

    # Asegurar que el array esté en rango 0-255 uint8
    img_arr = np.clip(img_arr, 0, 255).astype(np.uint8)

    pil_img = Image.fromarray(img_arr, mode="RGB")
    pil_img = pil_img.resize(target_size, Image.Resampling.LANCZOS)
    pil_img.save(output_path)
    return True

