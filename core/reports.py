"""
core/reports.py
SIEI – Generación del resumen ejecutivo al final del procesamiento.
"""

import os
import time


def generate_summary(global_buildings, processed_tiles, out_dir, tif_path,
                     tile_size_m, cumulative_cost):
    """
    Genera un archivo Markdown con el resumen ejecutivo del análisis.
    """
    total       = len(global_buildings)
    derrumbados = sum(1 for b in global_buildings
                      if b["estado"].lower().strip() == "derrumbado")
    afectados   = sum(1 for b in global_buildings
                      if b["estado"].lower().strip() == "posiblemente afectado")
    no_afect    = sum(1 for b in global_buildings
                      if b["estado"].lower().strip() == "no afectado")
    revision    = sum(1 for b in global_buildings
                      if b["estado"].lower().strip() == "revision humana")

    pct_derrumbado = (derrumbados / total * 100) if total > 0 else 0
    pct_afectado   = (afectados   / total * 100) if total > 0 else 0
    pct_no_afect   = (no_afect    / total * 100) if total > 0 else 0
    pct_revision   = (revision    / total * 100) if total > 0 else 0

    tiles_con_dano = sum(
        1 for tile in processed_tiles
        if any(b["tile_row"] == tile[0] and b["tile_col"] == tile[1] and
               b["estado"].lower().strip() in ("derrumbado", "posiblemente afectado")
               for b in global_buildings)
    )

    lines = [
        "# SIEI – Resumen Ejecutivo del Análisis",
        "",
        f"**Fecha de generación:** {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"**Mosaico analizado:** `{os.path.basename(tif_path)}`",
        f"**Resolución de teselas:** {tile_size_m} m",
        f"**Teselas procesadas:** {len(processed_tiles)}",
        f"**Costo estimado total:** ${cumulative_cost:.4f} USD",
        "",
        "---",
        "",
        "## Resumen de Infraestructuras Detectadas",
        "",
        f"| Estado               | Cantidad | Porcentaje |",
        f"|----------------------|----------|------------|",
        f"| 🔴 Derrumbado        | {derrumbados:>8} | {pct_derrumbado:>9.1f}% |",
        f"| 🟠 Posiblemente afectado | {afectados:>4} | {pct_afectado:>9.1f}% |",
        f"| 🟢 No afectado       | {no_afect:>8} | {pct_no_afect:>9.1f}% |",
        f"| 🟡 Revisión humana   | {revision:>8} | {pct_revision:>9.1f}% |",
        f"| **TOTAL**            | **{total:>6}** | **100%**   |",
        "",
        "---",
        "",
        "## Análisis Espacial",
        "",
        f"- **Teselas con daño detectado:** {tiles_con_dano} de {len(processed_tiles)}",
        f"- **Tasa de afectación territorial:** {(tiles_con_dano / len(processed_tiles) * 100):.1f}%"
        if processed_tiles else "- Sin datos de teselas.",
        "",
        "---",
        "",
        "## Archivos de Salida",
        "",
        "| Archivo | Descripción |",
        "|---------|-------------|",
        "| `reporte_infraestructura.csv` | Tabla completa de edificaciones detectadas |",
        "| `reporte_infraestructura.geojson` | Capa de puntos para QGIS |",
        "| `reporte_cuadriculas.geojson` | Capa de zonificación (grid) para QGIS |",
        "| `costos_procesamiento.txt` | Log detallado de tokens y costos por tile |",
        "| `derrumbado/` | Imágenes antes/después de edificaciones colapsadas |",
        "| `posiblemente_afectado/` | Imágenes de edificaciones con daños parciales |",
        "| `no_afectado/` | Imágenes de edificaciones sin daño |",
        "| `revision_humana/` | Casos dudosos para validación manual |",
        "",
        "---",
        "",
        "*Generado automáticamente por SIEI – Sistema de Identificación de Estado de Infraestructura*",
    ]

    report_path = os.path.join(out_dir, "resumen_ejecutivo.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"\nResumen ejecutivo guardado en: {report_path}")
    return report_path
