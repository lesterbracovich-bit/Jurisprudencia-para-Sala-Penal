#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Fusionador de Auditoría + GitHub + Máximas Locales y Publicación
================================================================
Fusiona de forma segura las tres fuentes sin perder datos:
  1. Base auditada (`jurisprudencia_ia_auditada.db`), conservando todas las
     decisiones de auditoría (`MANTENIDA`, `CORREGIDA`, `ELIMINADA`, `INSERTADA`,
     `CONFIRMADA_VACIA`).
  2. Base viva en GitHub (`main/jurisprudencia_ia.db`), descargada al momento
     mediante `git clone` (salvo `--sin-github`), preservando sentencias nuevas,
     `estado_bloques` y cursores de `control_web` más avanzados.
  3. Base local (`jurisprudencia_ia.db`), conservando extractos locales que
     aún no estén en las anteriores (ej. documentos locales o Art. 452 COPP).

Luego actualiza `jurisprudencia_ia.db` y `reporte_jurisprudencia.csv` locales,
y opcionalmente (`--subir-github`) hace `git commit` + `git push` automático a `main`.

Uso:
    python fusionar_y_publicar.py                 # Descarga GitHub, fusiona y exporta CSV
    python fusionar_y_publicar.py --subir-github  # Fusiona con GitHub, exporta CSV y sube a main
    python fusionar_y_publicar.py --sin-github    # Fusiona solo archivos locales (sin red)
"""

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import extractor_web
from extractor_web import (
    BASE_DIR,
    CSV_PATH,
    DB_PATH,
    _son_misma_sentencia,
    asegurar_columnas_enlace,
    count_sentencias,
    export_csv,
    parse_fecha,
    son_mismo_tema,
)

GITHUB_REPO_URL = "https://github.com/lesterbracovich-bit/Jurisprudencia-para-Sala-Penal.git"
DEFAULT_AUDIT_DB = os.path.join(BASE_DIR, "jurisprudencia_ia_auditada.db")


def _buscar_coincidencia_destino(
    cur_dst: sqlite3.Cursor, fila: tuple
) -> tuple[int, str, str] | None:
    """
    Comprueba si la máxima de origen ya existe en destino (misma sentencia y tema).
    Retorna `(row_id, enlace_actual, tipo_decision_actual)` si existe, o `None` en caso contrario.
    """
    numero, sala, fecha, tema, extracto, contenido_citado = (
        fila[0],
        fila[1],
        fila[2],
        fila[3],
        fila[4],
        fila[5],
    )
    cur_dst.execute(
        "SELECT id, COALESCE(tema,''), COALESCE(extracto,''), COALESCE(contenido_citado,''), "
        "COALESCE(fecha,''), COALESCE(enlace,''), COALESCE(tipo_decision,'') "
        "FROM sentencias WHERE numero = ? AND sala = ?",
        (numero, sala),
    )
    for row_id, et, ee, ec, ef, enlace_dst, tipo_dst in cur_dst.fetchall():
        if not _son_misma_sentencia(numero, fecha, numero, ef):
            continue
        if son_mismo_tema(tema, extracto, et, ee, contenido_citado, ec):
            return row_id, enlace_dst, tipo_dst
    return None


def _existe_en_destino(cur_dst: sqlite3.Cursor, fila: tuple) -> bool:
    """Compatibilidad: indica si la máxima de origen ya existe en destino."""
    return _buscar_coincidencia_destino(cur_dst, fila) is not None


def _tablas_sqlite(cur: sqlite3.Cursor) -> set[str]:
    return {
        r[0]
        for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _cargar_estado_auditoria(cur_dst: sqlite3.Cursor) -> tuple[set[str], set[str]]:
    """
    Devuelve `(archivos_auditados, archivos_eliminados)` desde `auditoria_gemini35`.
    Cualquier sentencia con estado definitivo en auditoría no debe ser reinsertada
    ni sobreescrita con versiones previas de otras copias de la BD.
    """
    if "auditoria_gemini35" not in _tablas_sqlite(cur_dst):
        return set(), set()
    filas = cur_dst.execute(
        "SELECT archivo, estado FROM auditoria_gemini35 WHERE estado NOT IN ('PENDIENTE', 'ERROR')"
    ).fetchall()
    auditados = {r[0] for r in filas if r[0]}
    eliminados = {r[0] for r in filas if r[0] and r[1] == "ELIMINADA"}
    return auditados, eliminados


def _respaldar_metadatos_si_faltan(
    cur_dst: sqlite3.Cursor,
    row_id: int,
    enlace_dst: str,
    tipo_dst: str,
    enlace_src: str,
    enlace_estado_src: str,
    tipo_src: str,
) -> None:
    if not enlace_dst and enlace_src:
        cur_dst.execute(
            "UPDATE sentencias SET enlace = ?, enlace_estado = ? WHERE id = ?",
            (enlace_src, enlace_estado_src, row_id),
        )
    if not tipo_dst and tipo_src:
        cur_dst.execute(
            "UPDATE sentencias SET tipo_decision = ? WHERE id = ?",
            (tipo_src, row_id),
        )


def _fusionar_sentencias_fuente(
    cur_src: sqlite3.Cursor,
    cur_dst: sqlite3.Cursor,
    archivos_auditados: set[str],
    archivos_eliminados: set[str],
) -> tuple[int, int, int]:
    """Fusiona `sentencias` de una fuente respetando los fallos de la auditoría."""
    insertadas = 0
    omitidas = 0
    omitidas_audit = 0

    cols_src = {r[1] for r in cur_src.execute("PRAGMA table_info(sentencias)").fetchall()}
    col_tipo_sql = "COALESCE(tipo_decision, '')" if "tipo_decision" in cols_src else "''"

    filas_src = cur_src.execute(
        f"""
        SELECT numero, sala, COALESCE(fecha, ''), COALESCE(tema, ''),
               COALESCE(extracto, ''), COALESCE(contenido_citado, ''),
               COALESCE(ratificaciones, ''), COALESCE(archivo_origen, ''),
               COALESCE(enlace, ''), COALESCE(enlace_estado, ''),
               {col_tipo_sql}
        FROM sentencias
        ORDER BY id ASC
        """
    ).fetchall()

    for fila in filas_src:
        archivo_origen = fila[7]
        enlace_src = fila[8]
        enlace_estado_src = fila[9]
        tipo_src = fila[10]

        if archivo_origen and archivo_origen in archivos_auditados:
            omitidas_audit += 1
            if archivo_origen not in archivos_eliminados and (enlace_src or tipo_src):
                match = _buscar_coincidencia_destino(cur_dst, fila)
                if match:
                    _respaldar_metadatos_si_faltan(
                        cur_dst, match[0], match[1], match[2],
                        enlace_src, enlace_estado_src, tipo_src,
                    )
            continue

        match = _buscar_coincidencia_destino(cur_dst, fila)
        if match is not None:
            omitidas += 1
            _respaldar_metadatos_si_faltan(
                cur_dst, match[0], match[1], match[2],
                enlace_src, enlace_estado_src, tipo_src,
            )
            continue

        cur_dst.execute(
            """
            INSERT INTO sentencias (
                numero, sala, fecha, tema, extracto, contenido_citado,
                ratificaciones, archivo_origen, enlace, enlace_estado, tipo_decision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            fila,
        )
        insertadas += 1

    return insertadas, omitidas, omitidas_audit


def _fusionar_estado_bloques_fuente(
    cur_src: sqlite3.Cursor,
    cur_dst: sqlite3.Cursor,
    archivos_auditados: set[str],
    archivos_eliminados: set[str],
) -> int:
    """Copia bloques faltantes desde la fuente sin revertir bloques ya auditados/eliminados."""
    if "estado_bloques" not in _tablas_sqlite(cur_src):
        return 0
    if "estado_bloques" not in _tablas_sqlite(cur_dst):
        return 0

    fusionados = 0
    filas = cur_src.execute(
        """
        SELECT archivo, bloque_idx, total_bloques, estado,
               sentencias_detectadas, COALESCE(error_detalle, ''),
               COALESCE(fecha_actualizacion, '')
        FROM estado_bloques
        """
    ).fetchall()

    for archivo, bloque_idx, total_b, estado, detectadas, err_det, fecha_act in filas:
        if archivo in archivos_eliminados:
            continue
        existente = cur_dst.execute(
            "SELECT id, estado FROM estado_bloques WHERE archivo = ? AND bloque_idx = ?",
            (archivo, bloque_idx),
        ).fetchone()
        if existente is None:
            cur_dst.execute(
                """
                INSERT INTO estado_bloques (
                    archivo, bloque_idx, total_bloques, estado,
                    sentencias_detectadas, error_detalle, fecha_actualizacion
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (archivo, bloque_idx, total_b, estado, detectadas, err_det, fecha_act),
            )
            fusionados += 1
        elif (
            existente[1] != "EXITOSO"
            and estado == "EXITOSO"
            and archivo not in archivos_auditados
        ):
            cur_dst.execute(
                """
                UPDATE estado_bloques
                SET total_bloques = ?, estado = ?, sentencias_detectadas = ?,
                    error_detalle = ?, fecha_actualizacion = ?
                WHERE id = ?
                """,
                (total_b, estado, detectadas, err_det, fecha_act, existente[0]),
            )
            fusionados += 1

    return fusionados


def _fusionar_control_web_fuente(
    cur_src: sqlite3.Cursor,
    cur_dst: sqlite3.Cursor,
) -> int:
    """Fusiona `control_web` conservando las fechas y banderas de progreso más avanzadas."""
    if "control_web" not in _tablas_sqlite(cur_src):
        return 0
    cur_dst.execute(
        """
        CREATE TABLE IF NOT EXISTS control_web (
            clave TEXT PRIMARY KEY,
            valor TEXT,
            fecha_actualizacion TEXT
        )
        """
    )

    claves_control = 0
    for clave, valor, fecha_act in cur_src.execute(
        "SELECT clave, valor, fecha_actualizacion FROM control_web"
    ).fetchall():
        existente = cur_dst.execute(
            "SELECT valor FROM control_web WHERE clave = ?", (clave,)
        ).fetchone()
        if existente is None:
            cur_dst.execute(
                "INSERT INTO control_web (clave, valor, fecha_actualizacion) VALUES (?, ?, ?)",
                (clave, valor, fecha_act),
            )
            claves_control += 1
        elif clave.startswith(("ultima_fecha_procesada_", "ultima_fecha_historica_")):
            f_src = parse_fecha(valor)
            f_dst = parse_fecha(existente[0])
            if f_src and (not f_dst or f_src > f_dst):
                cur_dst.execute(
                    "UPDATE control_web SET valor = ?, fecha_actualizacion = ? WHERE clave = ?",
                    (valor, fecha_act, clave),
                )
                claves_control += 1
        elif (
            clave in ("historico_completado_003", "historico_interp_completado_003", "auditoria_gemini35_completada")
            and str(valor).strip() == "1"
            and str(existente[0]).strip() != "1"
        ):
            cur_dst.execute(
                "UPDATE control_web SET valor = ?, fecha_actualizacion = ? WHERE clave = ?",
                (valor, fecha_act, clave),
            )
            claves_control += 1

    return claves_control


def fusionar_bases_de_datos(
    origen_nuevas_db: str | list[str] | tuple[str, ...],
    base_auditada_db: str,
    salida_db: str,
    origenes_adicionales: list[str] | tuple[str, ...] | None = None,
) -> dict[str, int]:
    """
    Copia `base_auditada_db` sobre `salida_db` (vía archivo temporal atómico)
    e inserta máximas, bloques y cursores presentes en una o más BD fuente
    (típicamente GitHub `main` + `jurisprudencia_ia.db` local) sin duplicar ni
    revertir sentencias ya auditadas o eliminadas.
    """
    if not os.path.exists(base_auditada_db):
        raise FileNotFoundError(f"No existe la BD auditada: {base_auditada_db}")

    raw_sources = (
        list(origen_nuevas_db)
        if isinstance(origen_nuevas_db, (list, tuple))
        else [origen_nuevas_db]
    )
    if origenes_adicionales:
        raw_sources.extend(origenes_adicionales)

    auditada_abs = os.path.abspath(base_auditada_db)
    fuentes: list[str] = []
    vistas: set[str] = set()
    for p in raw_sources:
        if not p:
            continue
        p_abs = os.path.abspath(p)
        if p_abs == auditada_abs or p_abs in vistas:
            continue
        if os.path.exists(p_abs):
            vistas.add(p_abs)
            fuentes.append(p_abs)

    if not fuentes:
        raise FileNotFoundError(f"No existe ninguna BD origen válida: {raw_sources}")

    tmp_out = salida_db + ".tmp_merge"
    shutil.copy2(base_auditada_db, tmp_out)

    conn_dst = sqlite3.connect(tmp_out)
    insertadas = 0
    omitidas = 0
    omitidas_audit = 0
    bloques_fusionados = 0
    claves_control = 0

    try:
        asegurar_columnas_enlace(conn_dst)
        cur_dst = conn_dst.cursor()
        archivos_auditados, archivos_eliminados = _cargar_estado_auditoria(cur_dst)

        for src_path in fuentes:
            conn_src = sqlite3.connect(src_path)
            try:
                cur_src = conn_src.cursor()
                ins, omi, omi_aud = _fusionar_sentencias_fuente(
                    cur_src, cur_dst, archivos_auditados, archivos_eliminados
                )
                insertadas += ins
                omitidas += omi
                omitidas_audit += omi_aud
                bloques_fusionados += _fusionar_estado_bloques_fuente(
                    cur_src, cur_dst, archivos_auditados, archivos_eliminados
                )
                claves_control += _fusionar_control_web_fuente(cur_src, cur_dst)
            finally:
                conn_src.close()

        conn_dst.commit()
    finally:
        conn_dst.close()

    os.replace(tmp_out, salida_db)
    return {
        "insertadas": insertadas,
        "omitidas_por_existir": omitidas,
        "omitidas_por_auditoria": omitidas_audit,
        "bloques_fusionados": bloques_fusionados,
        "claves_control": claves_control,
    }


def _git_run(repo_dir: str, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", repo_dir, *args],
        capture_output=True,
        text=True,
    )


def _clonar_repo_github(repo_dir: str, repo_url: str = GITHUB_REPO_URL) -> bool:
    """Clona la rama `main` del repositorio en `repo_dir`."""
    print("\n🚀 Clonando repositorio de GitHub (rama main)...")
    res_clone = subprocess.run(
        ["git", "clone", "--depth", "1", "--branch", "main", repo_url, repo_dir],
        capture_output=True,
        text=True,
    )
    if res_clone.returncode != 0:
        print(f"❌ Error en git clone: {res_clone.stderr.strip()}")
        return False
    return True


def _publicar_en_repo_clonado(
    repo_dir: str,
    db_path: str,
    csv_path: str,
    commit_msg: str,
) -> tuple[bool, bool, str]:
    """
    Copia BD + CSV sobre un repo clonado, hace commit y ejecuta push.
    Retorna `(ok, es_conflicto_remoto, error_msg)`.
    """
    shutil.copy2(db_path, os.path.join(repo_dir, "jurisprudencia_ia.db"))
    if os.path.exists(csv_path):
        shutil.copy2(csv_path, os.path.join(repo_dir, "reporte_jurisprudencia.csv"))

    _git_run(repo_dir, ["config", "user.name", "lesterbracovich-bit"])
    _git_run(repo_dir, ["config", "user.email", "lesterbracovich-bit@users.noreply.github.com"])
    _git_run(repo_dir, ["add", "jurisprudencia_ia.db"])
    if os.path.exists(os.path.join(repo_dir, "reporte_jurisprudencia.csv")):
        _git_run(repo_dir, ["add", "reporte_jurisprudencia.csv"])

    diff_check = _git_run(repo_dir, ["diff", "--staged", "--quiet"])
    if diff_check.returncode == 0:
        print("ℹ️  No hay cambios nuevos respecto a GitHub (repositorio ya actualizado).")
        return True, False, ""

    res_commit = _git_run(repo_dir, ["commit", "-m", commit_msg])
    if res_commit.returncode != 0:
        err = res_commit.stderr.strip() or res_commit.stdout.strip()
        return False, False, f"Error en git commit: {err}"

    res_push = _git_run(repo_dir, ["push", "origin", "main"])
    if res_push.returncode != 0:
        err = res_push.stderr.strip() or res_push.stdout.strip()
        low = err.lower()
        es_conflicto = any(
            tok in low for tok in ("non-fast-forward", "fetch first", "rejected", "failed to push")
        )
        return False, es_conflicto, f"Error en git push: {err}"

    print("✅ Cambios subidos exitosamente a GitHub (rama main).")
    return True, False, ""


def subir_a_github(
    db_path: str,
    csv_path: str,
    repo_url: str = GITHUB_REPO_URL,
    commit_msg: str = "🔎 Fusión auditoría Gemini 3.5 + nuevas máximas locales [skip ci]",
) -> bool:
    """Clona `main` en un directorio temporal, actualiza BD + CSV y ejecuta git push."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        repo_dir = os.path.join(tmpdir, "repo")
        if not _clonar_repo_github(repo_dir, repo_url):
            return False
        ok, _, err = _publicar_en_repo_clonado(repo_dir, db_path, csv_path, commit_msg)
        if not ok and err:
            print(f"❌ {err}")
        return ok


def _ejecutar_fusion_y_export(
    origenes: list[str],
    auditada: str,
    salida: str,
    csv_out: str,
) -> dict[str, int]:
    res = fusionar_bases_de_datos(origenes, auditada, salida)
    print(f"  ✅ Máximas nuevas fusionadas: {res['insertadas']}")
    print(f"  🔄 Máximas ya existentes:     {res['omitidas_por_existir']}")
    print(f"  🛡️  Omitidas por auditoría:   {res['omitidas_por_auditoria']}")
    print(f"  📦 Bloques estado fusionados: {res['bloques_fusionados']}")
    print(f"  🧭 Cursores control_web act.: {res['claves_control']}")

    extractor_web.DB_PATH = salida
    extractor_web.CSV_PATH = csv_out
    conn = sqlite3.connect(salida)
    try:
        total_ext, sent_unicas = count_sentencias(conn)
        print(f"  📋 Total extractos finales:   {total_ext} ({sent_unicas} sentencias únicas)")
        export_csv(conn)
    finally:
        conn.close()
    return res


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fusiona BD auditada con GitHub y máximas locales, y publica en GitHub."
    )
    parser.add_argument(
        "--origen-nuevas",
        default=DB_PATH,
        help="BD local con máximas adicionales (por defecto jurisprudencia_ia.db)",
    )
    parser.add_argument(
        "--auditada",
        default=DEFAULT_AUDIT_DB,
        help="BD auditada (por defecto jurisprudencia_ia_auditada.db)",
    )
    parser.add_argument(
        "--salida",
        default=DB_PATH,
        help="BD de salida unificada (por defecto jurisprudencia_ia.db)",
    )
    parser.add_argument("--csv", default=CSV_PATH, help="CSV exportado final")
    parser.add_argument(
        "--sin-github",
        action="store_true",
        help="No descarga la BD actual desde GitHub antes de fusionar (solo archivos locales)",
    )
    parser.add_argument(
        "--subir-github",
        action="store_true",
        help="Sube jurisprudencia_ia.db y reporte_jurisprudencia.csv a GitHub",
    )
    args = parser.parse_args()

    origen = os.path.abspath(args.origen_nuevas)
    auditada = os.path.abspath(args.auditada)
    salida = os.path.abspath(args.salida)
    csv_out = os.path.abspath(args.csv)
    commit_msg = "🔎 Fusión auditoría Gemini 3.5 + GitHub + máximas locales [skip ci]"

    print("=" * 60)
    print("  FUSIÓN DE AUDITORÍA GEMINI 3.5 + GITHUB + MÁXIMAS LOCALES")
    print("=" * 60)

    if args.sin_github:
        if args.subir_github:
            print("❌ No se pueden combinar --sin-github y --subir-github.")
            return 1
        _ejecutar_fusion_y_export([origen], auditada, salida, csv_out)
        return 0

    # Si `salida` es también `origen` (caso por defecto con `jurisprudencia_ia.db`),
    # conservamos una copia intacta de `origen` para que un eventual reintento tras
    # conflicto remoto siga viendo las máximas locales originales.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work_tmp:
        origen_fuente = origen
        if os.path.exists(origen):
            origen_snapshot = os.path.join(work_tmp, "origen_local.db")
            shutil.copy2(origen, origen_snapshot)
            origen_fuente = origen_snapshot

        for intento in range(2):
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
                repo_dir = os.path.join(tmpdir, "repo")
                if not _clonar_repo_github(repo_dir):
                    return 1

                github_db = os.path.join(repo_dir, "jurisprudencia_ia.db")
                fuentes = [p for p in (github_db, origen_fuente) if os.path.exists(p)]
                _ejecutar_fusion_y_export(fuentes, auditada, salida, csv_out)

                if not args.subir_github:
                    return 0

                ok, es_conflicto, err = _publicar_en_repo_clonado(
                    repo_dir, salida, csv_out, commit_msg
                )
                if ok:
                    return 0
                if es_conflicto and intento == 0:
                    print("⚠️  GitHub avanzó durante la fusión; reintentando con el último commit...")
                    continue
                print(f"❌ {err}")
                return 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
