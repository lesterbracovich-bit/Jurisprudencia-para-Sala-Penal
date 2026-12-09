#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Clasificador Oficial de Tipos de Decisión TSJ (Sin API Keys de IA)
==================================================================
Recorre los registros almacenados en `jurisprudencia_ia.db` que aún no tienen
`tipo_decision`, consulta el listado JSON oficial de la API del TSJ por fecha
y sala (sin descargar HTML ni consumir cuota de IA) y asigna la categoría
canónica de decisión en la columna `tipo_decision`.

Para documentos locales o registros sin fecha/coincidencia en la API del TSJ,
aplica un respaldo conservador sobre la URL oficial, tema, extracto y cita.

Uso:
    python clasificador_decisiones.py                    # Clasifica solo filas sin tipo_decision
    python clasificador_decisiones.py --reclasificar-todo # Reevalúa toda la base de datos
    python clasificador_decisiones.py --solo-local        # Clasifica sin consultar red/TSJ
    python clasificador_decisiones.py --sin-csv           # No exporta CSV al finalizar
    python clasificador_decisiones.py --db ruta.db        # Opera sobre una BD específica
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import sqlite3
import sys
import threading
import time

import requests
import urllib3

from enlazador_tsj import (
    _coincide_sentencia,
    normalizar_fecha_tsj,
    normalizar_numero,
    normalizar_texto_basico,
    resolver_sala_id,
)
from extractor_web import (
    DB_PATH as DEFAULT_DB_PATH,
    TIPOS_DECISION_ORDEN,
    asegurar_columnas_enlace,
    determinar_tipo_decision,
    export_csv,
    inferir_tipo_decision_por_texto,
    init_db,
    listar_sentencias_por_fecha,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def _sincronizar_tipos_locales(conn) -> int:
    """
    Copia `tipo_decision` entre extractos de la misma sentencia dentro de la BD
    para evitar consultas redundantes a la API del TSJ.
    """
    cur = conn.cursor()
    cur.execute(
        "SELECT numero, sala, COALESCE(fecha, ''), TRIM(tipo_decision) "
        "FROM sentencias WHERE COALESCE(TRIM(tipo_decision), '') != ''"
    )
    mapa = {}
    for num, sala, fecha, tipo_dec in cur.fetchall():
        key = (
            normalizar_numero(num),
            normalizar_texto_basico(sala),
            normalizar_fecha_tsj(fecha) or str(fecha or "").strip(),
        )
        mapa.setdefault(key, tipo_dec)

    if not mapa:
        return 0

    cur.execute(
        "SELECT id, numero, sala, COALESCE(fecha, '') "
        "FROM sentencias WHERE COALESCE(TRIM(tipo_decision), '') = ''"
    )
    actualizados = []
    for row_id, num, sala, fecha in cur.fetchall():
        key = (
            normalizar_numero(num),
            normalizar_texto_basico(sala),
            normalizar_fecha_tsj(fecha) or str(fecha or "").strip(),
        )
        tipo_dec = mapa.get(key)
        if tipo_dec:
            actualizados.append((tipo_dec, row_id))

    if actualizados:
        cur.executemany("UPDATE sentencias SET tipo_decision = ? WHERE id = ?", actualizados)
        conn.commit()
    return len(actualizados)


def _consultar_dia_tsj(fecha_tsj: str, sala_id: str) -> tuple[tuple[str, str], list[dict], bool]:
    """Consulta el listado JSON oficial del TSJ para (fecha_tsj, sala_id) con reintento."""
    session = requests.Session()
    session.verify = False
    try:
        sents, ok = ([], False)
        for intento in range(1, 3):
            sents, ok = listar_sentencias_por_fecha(session, fecha_tsj, sala_id, return_ok=True)
            if ok:
                break
            if intento < 2:
                time.sleep(1.5)
        return (fecha_tsj, sala_id), sents, ok
    finally:
        session.close()


def _parse_args(argv: list[str]) -> dict:
    db_path = DEFAULT_DB_PATH
    if "--db" in argv:
        idx = argv.index("--db")
        if idx + 1 < len(argv):
            db_path = os.path.abspath(argv[idx + 1])

    return {
        "db_path": db_path,
        "reclasificar_todo": "--reclasificar-todo" in argv,
        "solo_local": "--solo-local" in argv,
        "sin_csv": "--sin-csv" in argv,
    }


def clasificar_base_datos(
    db_path: str = DEFAULT_DB_PATH,
    reclasificar_todo: bool = False,
    solo_local: bool = False,
    sin_csv: bool = False,
) -> dict:
    """Clasifica los registros pendientes de `sentencias` en `db_path`."""
    if not os.path.exists(db_path):
        if db_path == DEFAULT_DB_PATH:
            conn = init_db()
        else:
            raise FileNotFoundError(f"No existe la base de datos: {db_path}")
    else:
        conn = sqlite3.connect(db_path)

    try:
        asegurar_columnas_enlace(conn)

        sincronizados = 0
        if not reclasificar_todo:
            sincronizados = _sincronizar_tipos_locales(conn)

        cur = conn.cursor()
        if reclasificar_todo:
            cur.execute(
                "SELECT id, numero, sala, COALESCE(fecha, ''), COALESCE(tema, ''), "
                "COALESCE(extracto, ''), COALESCE(contenido_citado, ''), "
                "COALESCE(archivo_origen, ''), COALESCE(enlace, '') "
                "FROM sentencias ORDER BY id"
            )
        else:
            cur.execute(
                "SELECT id, numero, sala, COALESCE(fecha, ''), COALESCE(tema, ''), "
                "COALESCE(extracto, ''), COALESCE(contenido_citado, ''), "
                "COALESCE(archivo_origen, ''), COALESCE(enlace, '') "
                "FROM sentencias WHERE COALESCE(TRIM(tipo_decision), '') = '' ORDER BY id"
            )
        pendientes = cur.fetchall()

        print("=" * 60)
        print("⚖️  CLASIFICADOR DE TIPOS DE DECISIÓN TSJ")
        print(f"   Base de datos:        {db_path}")
        print(f"   Sincronizados local:  {sincronizados}")
        print(f"   Pendientes evaluar:   {len(pendientes)}")
        print("=" * 60)

        cache_listas: dict[tuple[str, str], list[dict]] = {}
        fechas_unicas: set[tuple[str, str]] = set()
        if not solo_local and pendientes:
            for row in pendientes:
                fecha_tsj = normalizar_fecha_tsj(row[3])
                sala_id = resolver_sala_id(row[2])
                if fecha_tsj and sala_id:
                    fechas_unicas.add((fecha_tsj, sala_id))

            if fechas_unicas:
                print(f"🌐 Consultando {len(fechas_unicas)} combinación(es) fecha/sala en la API del TSJ...")
                lock = threading.Lock()
                ok_dias = 0
                fail_dias = 0
                with ThreadPoolExecutor(max_workers=8) as ex:
                    futures = [ex.submit(_consultar_dia_tsj, f, s) for f, s in sorted(fechas_unicas)]
                    for fut in as_completed(futures):
                        key, sents, ok = fut.result()
                        with lock:
                            if ok:
                                cache_listas[key] = sents
                                ok_dias += 1
                            else:
                                fail_dias += 1
                print(f"   ✔ Consultas API exitosas: {ok_dias}/{len(fechas_unicas)} (fallidas: {fail_dias})")

        updates = []
        por_api = 0
        por_fallback = 0
        conteo_tipos = Counter()

        for row in pendientes:
            row_id, numero, sala, fecha, tema, extracto, contenido_citado, archivo_origen, enlace = row
            fecha_tsj = normalizar_fecha_tsj(fecha)
            sala_id = resolver_sala_id(sala)
            num_norm = normalizar_numero(numero)

            item_match = None
            if not solo_local and fecha_tsj and sala_id and (fecha_tsj, sala_id) in cache_listas:
                for item in cache_listas[(fecha_tsj, sala_id)]:
                    if _coincide_sentencia(item, num_norm):
                        item_match = item
                        break

            if item_match is not None:
                tipo_dec = determinar_tipo_decision(item_match)
                if tipo_dec == "Otros / Doctrina general" and not (item_match.get("decision_resumen") or "").strip():
                    tipo_dec = inferir_tipo_decision_por_texto(
                        tema=tema,
                        extracto=extracto,
                        contenido_citado=contenido_citado,
                        enlace=enlace or item_match.get("url", ""),
                        archivo_origen=archivo_origen,
                    )
                por_api += 1
            else:
                tipo_dec = inferir_tipo_decision_por_texto(
                    tema=tema,
                    extracto=extracto,
                    contenido_citado=contenido_citado,
                    enlace=enlace,
                    archivo_origen=archivo_origen,
                )
                por_fallback += 1

            updates.append((tipo_dec, row_id))
            conteo_tipos[tipo_dec] += 1

        if updates:
            cur.executemany("UPDATE sentencias SET tipo_decision = ? WHERE id = ?", updates)
            conn.commit()

        # Distribución global en la BD
        dist_total = dict(
            cur.execute(
                "SELECT COALESCE(NULLIF(TRIM(tipo_decision), ''), 'Sin clasificar'), COUNT(*) "
                "FROM sentencias GROUP BY 1"
            ).fetchall()
        )

        print("\n📊 RESUMEN DE CLASIFICACIÓN:")
        print(f"   • Clasificadas vía API TSJ:    {por_api}")
        print(f"   • Clasificadas vía respaldo:   {por_fallback}")
        print(f"   • Total actualizadas ahora:    {len(updates)}")
        print("\n📌 Distribución total en la base de datos:")
        orden_visto = list(TIPOS_DECISION_ORDEN) + [
            k for k in sorted(dist_total) if k not in TIPOS_DECISION_ORDEN
        ]
        for cat in orden_visto:
            if cat in dist_total:
                print(f"   - {cat:42s}: {dist_total[cat]}")

        if not sin_csv and (updates or sincronizados) and os.path.abspath(db_path) == os.path.abspath(DEFAULT_DB_PATH):
            export_csv(conn)

        return {
            "sincronizados": sincronizados,
            "evaluados": len(pendientes),
            "por_api": por_api,
            "por_fallback": por_fallback,
            "distribucion": dist_total,
        }
    finally:
        conn.close()


def main() -> int:
    opts = _parse_args(sys.argv[1:])
    clasificar_base_datos(**opts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
