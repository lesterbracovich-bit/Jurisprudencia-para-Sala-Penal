#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Auditor y Corrector Local de Extractos Analizados por Gemini 3.5 Flash-Lite
==========================================================================
Ejecución local en PC que:
  1. Lee las claves API desde `Apis.txt` (Ai studio Api, Open router APi, Api nvidia)
     o desde variables de entorno.
  2. Si la base de datos local (`jurisprudencia_ia.db`) no contiene aún los registros
     históricos recientes (ej. está desactualizada frente a GitHub), descarga de forma
     segura la última `jurisprudencia_ia.db` desde GitHub (respaldando la previa).
  3. Examina todas las sentencias analizadas por `gemini-3.5-flash-lite` listadas en
     `objetivos_gemini35.json` usando los modelos de mayor capacidad de `llm_client.py`:
       - Primero audita los extractos actualmente guardados en `sentencias`
         (mantiene los correctos, corrige los defectuosos y elimina los inválidos).
       - Luego reexamina las sentencias donde Gemini 3.5 devolvió 0 máximas para
         recuperar doctrina válida omitida.
  4. Guarda progreso incremental en `auditoria_gemini35` (permite pausar y reanudar)
     y exporta `reporte_jurisprudencia.csv`.

Uso en PC:
    python auditor_gemini35.py                  # Audita pendientes (extractos guardados primero)
    python auditor_gemini35.py --solo-extracto  # Solo sentencias que tenían extracto previo
    python auditor_gemini35.py --solo-vacias    # Solo sentencias con 0 máximas previas
    python auditor_gemini35.py --limite 20      # Procesa como máximo N sentencias en esta corrida
    python auditor_gemini35.py --reprocesar     # Reaudita todas desde cero
    python auditor_gemini35.py --sin-sync-db    # No descarga la BD desde GitHub aunque falten datos
"""

import functools
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.request

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
print = functools.partial(print, flush=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
APIS_TXT_PATH = os.path.join(BASE_DIR, "Apis.txt")
OBJETIVOS_PATH = os.path.join(BASE_DIR, "objetivos_gemini35.json")
GITHUB_DB_URL = (
    "https://raw.githubusercontent.com/lesterbracovich-bit/"
    "Jurisprudencia-para-Sala-Penal/main/jurisprudencia_ia.db"
)
CLAVE_AUDITORIA_35_COMPLETADA = "auditoria_gemini35_completada"
AUDITOR_MAX_MINUTOS_POR_RUN = 140
MAX_AUDIT_TEXT_CHARS = 45_000


def cargar_apis_desde_txt(path: str = APIS_TXT_PATH) -> dict[str, int]:
    """
    Lee claves API desde `Apis.txt` (formatos flexibles como `Ai studio Api: ...`,
    `Open router APi: ...`, `Api nvidia:\\nnvapi-...` o `KEY=val`) y las inyecta
    en `os.environ` si no estaban ya definidas. No imprime claves en consola.
    """
    cargadas: dict[str, list[str]] = {"gemini": [], "openrouter": [], "nvidia": []}
    if not os.path.exists(path):
        return {k: 0 for k in cargadas}

    def _detect_provider(label: str) -> str:
        low = label.lower()
        if any(t in low for t in ("ai studio", "aistudio", "gemini", "google")):
            return "gemini"
        if "open router" in low or "openrouter" in low:
            return "openrouter"
        if "nvidia" in low:
            return "nvidia"
        return ""

    def _detect_by_prefix(token: str) -> str:
        if token.startswith("sk-or-"):
            return "openrouter"
        if token.startswith("nvapi-"):
            return "nvidia"
        if token.startswith(("AIza", "AQ.")):
            return "gemini"
        return ""

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()

    current_provider = ""
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        sep = None
        if "=" in line and (":" not in line or line.index("=") < line.index(":")):
            sep = "="
        elif ":" in line and not line.lower().startswith(("http://", "https://")):
            sep = ":"

        if sep:
            label, val = line.split(sep, 1)
            label_clean = label.strip()
            val_clean = val.strip().strip('"').strip("'")

            if label_clean.upper() in ("DRIVE_WEBHOOK_URL", "DRIVE_WEBHOOK_TOKEN"):
                if val_clean and not os.environ.get(label_clean.upper()):
                    os.environ[label_clean.upper()] = val_clean
                current_provider = ""
                continue

            prov = _detect_provider(label_clean)
            if prov:
                current_provider = prov
                if val_clean:
                    for item in re.split(r"[,;]+", val_clean):
                        tok = item.strip()
                        if tok and tok not in cargadas[prov]:
                            cargadas[prov].append(tok)
                continue

        # Línea sin etiqueta o continuación tras encabezado (ej: "Api nvidia:\nnvapi-...")
        for item in re.split(r"[,;\s]+", line):
            tok = item.strip().strip('"').strip("'")
            if not tok or len(tok) < 12:
                continue
            prov = _detect_by_prefix(tok) or current_provider
            if prov in cargadas and tok not in cargadas[prov]:
                cargadas[prov].append(tok)

    env_map = {
        "gemini": "GEMINI_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
        "nvidia": "NVIDIA_API_KEY",
    }
    for prov, env_var in env_map.items():
        if cargadas[prov]:
            existing = [k.strip() for k in os.environ.get(env_var, "").split(",") if k.strip()]
            merged = existing + [k for k in cargadas[prov] if k not in existing]
            os.environ[env_var] = ",".join(merged)

    return {k: len(v) for k, v in cargadas.items()}


# Cargar Apis.txt antes de importar extractor_web (que lee variables de entorno al importar)
_APIS_CARGADAS = cargar_apis_desde_txt()

import extractor_web
from extractor_web import (
    CSV_PATH,
    DB_PATH,
    FECHA_ACTUAL_INICIO,
    aislar_capitulo_decisorio,
    chunk_text,
    clasificar_pauta_decision,
    clasificar_pauta_historica,
    count_sentencias,
    descargar_texto_sentencia,
    determinar_tipo_decision,
    export_csv,
    extraer_ponente_de_texto,
    guardar_control,
    guardar_estado_bloque,
    init_client,
    init_db,
    insert_maximas,
    limpiar_y_validar_maxima,
    listar_sentencias_por_fecha,
    normalizar_texto,
    obtener_control,
    parse_fecha,
)
from llm_client import LimiteDiarioExcedidoError, select_model


AUDITORIA_PROMPT = """Actúa como un magistrado y experto revisor en Derecho Procesal Penal venezolano.
Debes AUDITAR una máxima jurídica que fue extraída previamente por un modelo liviano a partir del CAPÍTULO DECISORIO de una sentencia de la Sala de Casación Penal del Tribunal Supremo de Justicia de Venezuela.

DATOS DE LA SENTENCIA:
- Número: {numero}
- Sala: Sala de Casación Penal
- Fecha: {fecha}
- Ponente: {ponente}

PAUTA ORIGINAL DE LA SENTENCIA:
{instruccion_pauta}

EXTRACTO GUARDADO ACTUALMENTE EN LA BASE DE DATOS:
- Tema: {tema_actual}
- Extracto (resumen): {extracto_actual}
- Contenido citado: {contenido_actual}
- Ratificaciones: {ratificaciones_actual}

CRITERIOS ESTRICTOS DE AUDITORÍA:
1. ORIGINALIDAD DE LA SALA: La máxima debe corresponder a criterio o doctrina PROPIA redactada por la Sala en esta sentencia. Si el texto guardado es en realidad una cita textual de OTRA sentencia previa, una transcripción de denuncias/alegatos de las partes, un acto de instancia, encabezados o la parte dispositiva (PRIMERO/SEGUNDO), es INCORRECTO.
2. RELEVANCIA Y COMPLETITUD: Debe tener contenido doctrinario o ratio decidendi relevante y autónomo (mínimo 150 caracteres en "contenido_citado", sin terminar en ":" ni "[...]"). Si la sentencia solo aplica formalismos triviales sin sentar doctrina relevante, no debe tener máxima.
3. PRECISIÓN DEL RESUMEN Y TEMA: Verifica que "tema" (2 a 8 palabras) y "extracto" (3 a 5 líneas) reflejen con rigor jurídico el criterio real expuesto en "contenido_citado", y que "ratificaciones" indique solo sentencias previas realmente ratificadas allí (sin autorratificarse ni inventar).

POSIBLES VEREDICTOS:
- "CORRECTA": El extracto guardado cumple rigurosamente con los 3 criterios y no requiere cambios relevantes.
- "CORREGIR": El extracto guardado tiene defectos (por ejemplo: copió una cita ajena o alegato en vez de la doctrina de la Sala, está incompleto, el tema/extracto es impreciso o faltan/sobran ratificaciones), pero la sentencia SÍ contiene una máxima jurídica propia válida que lo reemplaza o mejora.
- "ELIMINAR": El extracto guardado es inválido/incorrecto y en este texto decisorio NO existe ninguna máxima doctrinaria propia relevante que deba conservarse.

Devuelve ÚNICAMENTE una lista JSON válida de UN (1) solo objeto (empezando con "[" y terminando con "]"), sin markdown ni texto adicional:
[
  {{
    "veredicto": "CORRECTA" | "CORREGIR" | "ELIMINAR",
    "motivo": "Explicación concisa (1 o 2 líneas) del hallazgo jurídico.",
    "maxima": null
  }}
]
Si el veredicto es "CORREGIR", reemplaza `null` en `"maxima"` por un objeto con estas claves exactas:
{{
  "numero": "{numero}",
  "sala": "Sala de Casación Penal",
  "fecha": "{fecha}",
  "tema": "...",
  "extracto": "...",
  "contenido_citado": "...",
  "ratificaciones": ""
}}

TEXTO DEL CAPÍTULO DECISORIO:
"""


def init_audit_db(conn: sqlite3.Connection) -> None:
    """Crea la tabla de control de auditoría si aún no existe."""
    conn.cursor().execute("""
        CREATE TABLE IF NOT EXISTS auditoria_gemini35 (
            archivo TEXT PRIMARY KEY,
            numero TEXT NOT NULL,
            fecha TEXT NOT NULL,
            maximas_previas INTEGER DEFAULT 0,
            estado TEXT NOT NULL,
            detalle TEXT DEFAULT '',
            fecha_auditoria TEXT
        )
    """)
    conn.commit()


def cargar_objetivos(path: str = OBJETIVOS_PATH) -> list[dict]:
    """Carga la lista de sentencias procesadas por Gemini 3.5."""
    if not os.path.exists(path):
        print(f"⚠ No se encontró el archivo de objetivos: {path}")
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def _sincronizar_db_desde_github_si_desactualizada(
    db_path: str,
    objetivos: list[dict],
) -> tuple[bool, bool]:
    """
    Si la BD local no contiene registros de las corridas auditadas (por ejemplo,
    es una copia vieja o no existe aún), descarga la versión más reciente desde GitHub
    dejando un respaldo local previo en `jurisprudencia_ia_backup_local.db`.
    Retorna `(sincronizada, bloqueo_o_error_critico)`.
    """
    archivos_obj = {o["archivo"] for o in objetivos}
    necesita_sync = False

    if not os.path.exists(db_path):
        necesita_sync = True
    else:
        conn = sqlite3.connect(db_path)
        try:
            cur = conn.cursor()
            tablas = {
                r[0]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "auditoria_gemini35" in tablas:
                auditadas = cur.execute(
                    "SELECT COUNT(*) FROM auditoria_gemini35 WHERE estado != 'PENDIENTE'"
                ).fetchone()[0]
                if auditadas > 0:
                    return False, False
            if "sentencias" not in tablas or "estado_bloques" not in tablas:
                necesita_sync = True
            else:
                en_bloques = {
                    r[0]
                    for r in cur.execute(
                        "SELECT DISTINCT archivo FROM estado_bloques"
                    ).fetchall()
                }
                coincidencias = len(archivos_obj & en_bloques)
                if coincidencias < max(1, len(archivos_obj) // 2):
                    necesita_sync = True
        finally:
            conn.close()

    if not necesita_sync:
        return False, False

    print(f"\n🌐 La base de datos ({os.path.basename(db_path)}) no tiene aún las corridas recientes de Gemini 3.5.")
    print("   Descargando `jurisprudencia_ia.db` actualizada desde GitHub...")
    tmp_path = db_path + ".tmp_download"
    try:
        req = urllib.request.Request(
            GITHUB_DB_URL, headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp_path, "wb") as out:
            shutil.copyfileobj(resp, out)

        test_conn = sqlite3.connect(tmp_path)
        try:
            total_gh = test_conn.execute("SELECT COUNT(*) FROM sentencias").fetchone()[0]
        finally:
            test_conn.close()

        if os.path.exists(db_path):
            backup_path = os.path.join(
                os.path.dirname(db_path), "jurisprudencia_ia_backup_local.db"
            )
            if not os.path.exists(backup_path):
                shutil.copy2(db_path, backup_path)
                print(f"   💾 Respaldo de BD local anterior guardado en: {os.path.basename(backup_path)}")

        os.replace(tmp_path, db_path)
        print(f"   ✔ BD actualizada desde GitHub ({total_gh} extractos cargados).")
        return True, False
    except Exception as exc:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        print(f"   ❌ No se pudo actualizar la BD desde GitHub: {exc}")
        return False, True


def sincronizar_objetivos_en_db(
    conn: sqlite3.Connection,
    objetivos: list[dict],
    reprocesar: bool = False,
) -> None:
    """Inserta en `auditoria_gemini35` los objetivos que falten sin alterar ya completados."""
    cur = conn.cursor()
    for item in objetivos:
        cur.execute(
            """
            INSERT OR IGNORE INTO auditoria_gemini35
                (archivo, numero, fecha, maximas_previas, estado, detalle, fecha_auditoria)
            VALUES (?, ?, ?, ?, 'PENDIENTE', '', '')
            """,
            (
                item["archivo"],
                str(item["numero"]),
                item["fecha"],
                int(item.get("maximas_35", 0)),
            ),
        )
    if reprocesar:
        cur.execute("UPDATE auditoria_gemini35 SET estado = 'PENDIENTE', detalle = ''")
        cur.execute(
            "DELETE FROM control_web WHERE clave = ?",
            (CLAVE_AUDITORIA_35_COMPLETADA,),
        )
    conn.commit()


def obtener_pendientes(
    conn: sqlite3.Connection,
    modo: str = "todos",
) -> list[dict]:
    """
    Devuelve la cola pendiente priorizando primero las sentencias que tienen
    extracto actualmente guardado en `sentencias`, luego las marcadas con
    `maximas_previas > 0` y finalmente las de `0` máximas previas.
    """
    filtro = ""
    if modo == "solo_extracto":
        filtro = "AND a.maximas_previas > 0"
    elif modo == "solo_vacias":
        filtro = "AND a.maximas_previas = 0"

    cur = conn.cursor()
    cur.execute(
        f"""
        SELECT a.archivo, a.numero, a.fecha, a.maximas_previas, a.estado,
               CASE WHEN EXISTS (
                   SELECT 1 FROM sentencias s WHERE s.archivo_origen = a.archivo
               ) THEN 1 ELSE 0 END AS tiene_fila
        FROM auditoria_gemini35 a
        WHERE a.estado IN ('PENDIENTE', 'ERROR') {filtro}
        ORDER BY
            tiene_fila DESC,
            CASE WHEN a.maximas_previas > 0 THEN 0 ELSE 1 END,
            substr(a.fecha, 7, 4) ASC,
            substr(a.fecha, 4, 2) ASC,
            substr(a.fecha, 1, 2) ASC,
            CAST(a.numero AS INTEGER) ASC,
            a.numero ASC
        """
    )
    return [
        {
            "archivo": r[0],
            "numero": r[1],
            "fecha": r[2],
            "maximas_previas": r[3],
            "estado": r[4],
            "tiene_fila": bool(r[5]),
        }
        for r in cur.fetchall()
    ]


def marcar_estado_auditoria(
    conn: sqlite3.Connection,
    archivo: str,
    estado: str,
    detalle: str = "",
) -> None:
    """Actualiza el estado de auditoría de una sentencia en SQLite."""
    conn.cursor().execute(
        """
        UPDATE auditoria_gemini35
        SET estado = ?, detalle = ?, fecha_auditoria = datetime('now', 'localtime')
        WHERE archivo = ?
        """,
        (estado, (detalle or "")[:300], archivo),
    )
    conn.commit()


def _seleccionar_texto_auditoria(texto_decisorio: str, contenido_actual: str) -> str:
    """Selecciona la ventana más representativa del capítulo decisorio (hasta 45k chars)."""
    if len(texto_decisorio) <= MAX_AUDIT_TEXT_CHARS:
        return texto_decisorio

    chunks = chunk_text(texto_decisorio, size=MAX_AUDIT_TEXT_CHARS, overlap=4_000)
    palabras_ref = {
        w for w in normalizar_texto(contenido_actual).split() if len(w) > 4
    }
    if not palabras_ref:
        return chunks[-1]

    mejor_chunk = chunks[-1]
    mejor_score = -1
    for ch in chunks:
        palabras_ch = set(normalizar_texto(ch).split())
        score = len(palabras_ref & palabras_ch)
        if score > mejor_score:
            mejor_score = score
            mejor_chunk = ch
    return mejor_chunk


def _preservar_ratificada_por(ratif_actual: str, ratif_nueva: str) -> str:
    """Conserva el sufijo 'Ratificada por ...' si sentencias posteriores ya lo agregaron."""
    m_por = re.search(r"(Ratificada\s+(?:por|en)\s+.+)$", ratif_actual or "", re.I)
    if not m_por:
        return ratif_nueva
    sufijo_por = m_por.group(1).strip()
    if not ratif_nueva:
        return sufijo_por
    if "ratificada" in ratif_nueva.lower():
        return ratif_nueva
    return f"{ratif_nueva} | {sufijo_por}"


def _normalizar_num(num: str) -> str:
    s = str(num or "").strip()
    return s.lstrip("0") or "0" if s.isdigit() else s


def _buscar_info_sentencia(
    session: requests.Session,
    day_cache: dict[str, tuple[list[dict], bool]],
    fecha: str,
    numero: str,
) -> tuple[dict | None, bool]:
    """Consulta (con caché por fecha) los metadatos oficiales de una sentencia en el TSJ."""
    if fecha not in day_cache:
        day_cache[fecha] = listar_sentencias_por_fecha(session, fecha, return_ok=True)
    lista, ok_api = day_cache[fecha]
    if not ok_api:
        return None, False

    num_norm = _normalizar_num(numero)
    for s in lista:
        if _normalizar_num(s.get("numero", "")) == num_norm:
            return s, True
    return None, True


def _obtener_extractos_db(conn: sqlite3.Connection, archivo: str) -> list[tuple]:
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, numero, sala, fecha, COALESCE(tema, ''), COALESCE(extracto, ''),
               COALESCE(contenido_citado, ''), COALESCE(ratificaciones, ''),
               COALESCE(enlace, ''), COALESCE(enlace_estado, '')
        FROM sentencias
        WHERE archivo_origen = ?
        ORDER BY id ASC
        """,
        (archivo,),
    )
    return cur.fetchall()


def _reemplazar_extracto_db(
    conn: sqlite3.Connection,
    archivo: str,
    filas_existentes: list[tuple],
    nueva_maxima: dict,
) -> None:
    """Actualiza la fila principal con la máxima corregida y limpia duplicados del mismo origen."""
    primera = filas_existentes[0]
    row_id = primera[0]
    ratif_actual = primera[7]
    ratif_final = _preservar_ratificada_por(
        ratif_actual, nueva_maxima.get("ratificaciones", "")
    )

    cur = conn.cursor()
    cur.execute(
        """
        UPDATE sentencias
        SET tema = ?, extracto = ?, contenido_citado = ?, ratificaciones = ?
        WHERE id = ?
        """,
        (
            nueva_maxima["tema"],
            nueva_maxima["extracto"],
            nueva_maxima["contenido_citado"],
            ratif_final,
            row_id,
        ),
    )
    if len(filas_existentes) > 1:
        cur.execute(
            "DELETE FROM sentencias WHERE archivo_origen = ? AND id != ?",
            (archivo, row_id),
        )
    conn.commit()


def _eliminar_extracto_db(conn: sqlite3.Connection, archivo: str) -> None:
    cur = conn.cursor()
    cur.execute("DELETE FROM sentencias WHERE archivo_origen = ?", (archivo,))
    cur.execute(
        "UPDATE estado_bloques SET sentencias_detectadas = 0 WHERE archivo = ?",
        (archivo,),
    )
    conn.commit()


def _reextraer_desde_cero(
    client,
    primary: str,
    fallback: str,
    texto_decisorio: str,
    numero: str,
    fecha: str,
    ponente: str,
    instruccion_pauta: str,
    max_m: int,
) -> tuple[list[dict], bool, str]:
    """Ejecuta `extract_maximas` de `extractor_web` sobre los bloques del capítulo decisorio."""
    from extractor_web import extract_maximas

    chunks = chunk_text(texto_decisorio)
    maximas_encontradas: list[dict] = []
    for chunk in chunks:
        cupo = max_m - len(maximas_encontradas) if max_m > 0 else 0
        if max_m > 0 and cupo <= 0:
            break
        res, ok, err = extract_maximas(
            client,
            primary,
            fallback,
            chunk,
            numero,
            fecha,
            ponente,
            instruccion_pauta=instruccion_pauta,
            max_permitidas=cupo,
        )
        if not ok:
            return [], False, err
        if res:
            for m in res:
                m["numero"] = numero
                m["fecha"] = fecha
            maximas_encontradas.extend(res)
            if max_m > 0 and len(maximas_encontradas) >= max_m:
                break
        time.sleep(1.5)
    return maximas_encontradas, True, ""


def _auditar_extracto_existente(
    conn: sqlite3.Connection,
    client,
    primary: str,
    fallback: str,
    archivo: str,
    numero: str,
    fecha: str,
    ponente: str,
    instruccion_pauta: str,
    max_m: int,
    texto_decisorio: str,
    filas_existentes: list[tuple],
) -> tuple[str, str]:
    """Audita una máxima guardada y la mantiene, corrige o elimina según corresponda."""
    primera = filas_existentes[0]
    tema_act, ext_act, cit_act, ratif_act = primera[4], primera[5], primera[6], primera[7]
    texto_auditoria = _seleccionar_texto_auditoria(texto_decisorio, cit_act)

    prompt = AUDITORIA_PROMPT.format(
        numero=numero,
        fecha=fecha,
        ponente=ponente or "No especificado",
        instruccion_pauta=instruccion_pauta,
        tema_actual=tema_act,
        extracto_actual=ext_act,
        contenido_actual=cit_act,
        ratificaciones_actual=ratif_act or "(ninguna)",
    ) + texto_auditoria

    res_list, ok, err = client.extract_json_list(
        prompt=prompt,
        preferred_label=primary,
        max_retries=4,
    )
    if not ok or not res_list or not isinstance(res_list[0], dict):
        return "ERROR", f"Fallo IA en auditoría: {err or 'respuesta vacía'}"

    resp_obj = res_list[0]
    veredicto = str(resp_obj.get("veredicto", "")).strip().upper()
    motivo = str(resp_obj.get("motivo", "")).strip()

    if veredicto in ("CORRECTA", "MANTENER", "VALIDA", "VÁLIDA"):
        return "MANTENIDA", motivo or "Extracto validado sin cambios."

    if veredicto == "ELIMINAR":
        _eliminar_extracto_db(conn, archivo)
        return "ELIMINADA", motivo or "Extracto descartado por no contener doctrina propia."

    if veredicto == "CORREGIR":
        cand = resp_obj.get("maxima")
        limpia = (
            limpiar_y_validar_maxima(cand, numero_esperado=numero)
            if isinstance(cand, dict)
            else None
        )
        if limpia is not None:
            limpia["numero"] = numero
            limpia["fecha"] = fecha
            _reemplazar_extracto_db(conn, archivo, filas_existentes, limpia)
            return "CORREGIDA", motivo or "Extracto corregido por modelo superior."

        nuevas, ok_re, err_re = _reextraer_desde_cero(
            client, primary, fallback, texto_decisorio, numero, fecha, ponente, instruccion_pauta, max_m
        )
        if not ok_re:
            return "ERROR", f"Fallo al reextraer tras CORREGIR: {err_re}"
        validas = [
            v
            for v in (limpiar_y_validar_maxima(m, numero_esperado=numero) for m in nuevas)
            if v
        ]
        if validas:
            validas[0]["numero"] = numero
            validas[0]["fecha"] = fecha
            _reemplazar_extracto_db(conn, archivo, filas_existentes, validas[0])
            return "CORREGIDA", motivo or "Extracto reemplazado tras reextracción."
        _eliminar_extracto_db(conn, archivo)
        return "ELIMINADA", motivo or "Sin máxima válida tras reextracción."

    return "ERROR", f"Veredicto no reconocido: {veredicto or '(vacío)'}"


def _procesar_objetivo(
    conn: sqlite3.Connection,
    session: requests.Session,
    day_cache: dict[str, tuple[list[dict], bool]],
    client,
    primary: str,
    fallback: str,
    item: dict,
) -> tuple[str, str]:
    """Ejecuta la auditoría completa de una sentencia individual."""
    archivo = item["archivo"]
    numero = item["numero"]
    fecha = item["fecha"]

    info, ok_api = _buscar_info_sentencia(session, day_cache, fecha, numero)
    if not ok_api:
        return "ERROR", "Error consultando API del TSJ"
    if info is None:
        return "OMITIDA", "Sentencia no encontrada en el listado TSJ de esa fecha"

    url = info["url"]
    ponente = info.get("ponente", "")
    texto, status_code = descargar_texto_sentencia(session, url, return_status=True)
    if not texto:
        if status_code == 404:
            return "OMITIDA", "HTML 404 en TSJ"
        return "ERROR", f"Error descargando HTML (status={status_code})"

    if not ponente:
        ponente = extraer_ponente_de_texto(texto)

    fecha_dt = parse_fecha(fecha)
    es_historico = bool(fecha_dt and fecha_dt < FECHA_ACTUAL_INICIO)
    if es_historico:
        categoria, _, max_m, instruccion_pauta = clasificar_pauta_historica(info, texto)
    else:
        categoria, _, max_m, instruccion_pauta = clasificar_pauta_decision(info, texto)

    filas_existentes = _obtener_extractos_db(conn, archivo)

    if categoria == "EXTRADICION" or categoria.startswith("OMITIDA_"):
        if filas_existentes:
            _eliminar_extracto_db(conn, archivo)
            return "ELIMINADA", f"Categoría {categoria}: extracto previo removido"
        return "OMITIDA", f"Categoría {categoria}"

    texto_decisorio, _ = aislar_capitulo_decisorio(texto)

    if filas_existentes:
        return _auditar_extracto_existente(
            conn, client, primary, fallback, archivo, numero, fecha,
            ponente, instruccion_pauta, max_m, texto_decisorio, filas_existentes,
        )

    nuevas, ok_re, err_re = _reextraer_desde_cero(
        client, primary, fallback, texto_decisorio, numero, fecha, ponente, instruccion_pauta, max_m
    )
    if not ok_re:
        return "ERROR", f"Fallo IA reextracción: {err_re}"

    if nuevas:
        tipo_decision = determinar_tipo_decision(info, texto)
        ins, _, dup = insert_maximas(
            conn, nuevas, archivo, modo_historico=es_historico, enlace=url, tipo_decision=tipo_decision
        )
        if ins > 0:
            guardar_estado_bloque(conn, archivo, 1, 1, "EXITOSO", ins, "Auditada/Recuperada")
            return "INSERTADA", f"Recuperada(s) {ins} máxima(s) omitida(s) por Gemini 3.5"
        if dup > 0:
            return "CONFIRMADA_VACIA", "Criterio ya existente en otra sentencia (duplicado)"

    return "CONFIRMADA_VACIA", "Confirmado sin máximas doctrinarias relevantes"


def _parse_args(argv: list[str]) -> dict:
    modo = "todos"
    if "--solo-extracto" in argv or "--solo-con-extracto" in argv:
        modo = "solo_extracto"
    elif "--solo-vacias" in argv:
        modo = "solo_vacias"

    def _opt_val(flag: str, default: str = "") -> str:
        if flag in argv:
            idx = argv.index(flag)
            if idx + 1 < len(argv):
                return argv[idx + 1].strip()
        return default

    limite = 0
    raw_lim = _opt_val("--limite")
    if raw_lim:
        try:
            limite = max(0, int(raw_lim))
        except ValueError:
            limite = 0

    return {
        "modo": modo,
        "limite": limite,
        "reprocesar": "--reprocesar" in argv,
        "sin_sync_db": "--sin-sync-db" in argv,
        "db_path": _opt_val("--db"),
        "csv_path": _opt_val("--csv"),
    }


def main() -> int:
    global DB_PATH, CSV_PATH
    opts = _parse_args(sys.argv[1:])

    if opts["db_path"]:
        custom_db = os.path.abspath(opts["db_path"])
        DB_PATH = custom_db
        extractor_web.DB_PATH = custom_db
        if not opts["csv_path"]:
            base_csv = os.path.splitext(custom_db)[0] + ".csv"
            CSV_PATH = base_csv
            extractor_web.CSV_PATH = base_csv
    if opts["csv_path"]:
        custom_csv = os.path.abspath(opts["csv_path"])
        CSV_PATH = custom_csv
        extractor_web.CSV_PATH = custom_csv

    print("=" * 60)
    print("  AUDITORÍA LOCAL – EXTRACTOS DE GEMINI 3.5 FLASH-LITE")
    print("  Revisión con Modelos de Alta Capacidad de Razonamiento")
    print("=" * 60)
    print(f"🗄  Base de datos objetivo: {DB_PATH}")

    if any(_APIS_CARGADAS.values()):
        print(
            f"🔑 Apis.txt cargado: Gemini ({_APIS_CARGADAS['gemini']}), "
            f"OpenRouter ({_APIS_CARGADAS['openrouter']}), "
            f"NVIDIA NIM ({_APIS_CARGADAS['nvidia']})"
        )
    else:
        print("ℹ️  No se cargaron claves nuevas desde Apis.txt (se usarán variables de entorno si existen).")

    objetivos = cargar_objetivos()
    if not objetivos:
        return 1

    if not opts["sin_sync_db"]:
        _, sync_error = _sincronizar_db_desde_github_si_desactualizada(DB_PATH, objetivos)
        if sync_error:
            print(
                "\n🛑 Se detuvo la auditoría para no analizar una base de datos desactualizada.\n"
                "   Si `jurisprudencia_ia.db` está abierta en el visor u otro script (ej. extractor_art452.py),\n"
                "   ciérralo o ejecuta: python auditor_gemini35.py --db jurisprudencia_ia_auditada.db"
            )
            return 1

    conn = init_db()
    init_audit_db(conn)
    sincronizar_objetivos_en_db(conn, objetivos, reprocesar=opts["reprocesar"])
    pendientes = obtener_pendientes(conn, modo=opts["modo"])

    if not pendientes:
        guardar_control(conn, CLAVE_AUDITORIA_35_COMPLETADA, "1")
        print("\n✅ No quedan sentencias pendientes de auditar. Auditoría completada.")
        conn.close()
        return 0

    if opts["limite"] > 0:
        pendientes = pendientes[: opts["limite"]]

    con_fila = sum(1 for p in pendientes if p["tiene_fila"])
    sin_fila = len(pendientes) - con_fila
    print(f"\n📋 Cola pendiente: {len(pendientes)} sentencia(s) ({con_fila} con extracto guardado en BD, {sin_fila} sin extracto en BD)")

    print("\n🤖 Inicializando cliente multi-proveedor de alta calidad...")
    client = init_client()
    print("\n🔍 Verificando modelos disponibles...")
    try:
        primary, fallback = select_model(client)
    except SystemExit:
        print("\n⏸️  Sin modelos disponibles por cuota/saturación en este momento; puedes reintentar luego.")
        conn.close()
        return 0

    print(f"\n✅ Modelo Primario: {primary}")
    print(f"🛡️  Modelo de Respaldo: {fallback}")

    session = requests.Session()
    session.verify = False
    day_cache: dict[str, tuple[list[dict], bool]] = {}
    start_time = time.monotonic()

    conteo = {
        "MANTENIDA": 0,
        "CORREGIDA": 0,
        "ELIMINADA": 0,
        "INSERTADA": 0,
        "CONFIRMADA_VACIA": 0,
        "OMITIDA": 0,
        "ERROR": 0,
    }
    hubo_cambios_bd = False
    limite_diario = False
    tiempo_limite = False

    for idx, item in enumerate(pendientes, 1):
        if (time.monotonic() - start_time) / 60.0 >= AUDITOR_MAX_MINUTOS_POR_RUN:
            print(f"\n⏱️  Tope preventivo de tiempo ({AUDITOR_MAX_MINUTOS_POR_RUN} min) alcanzado.")
            tiempo_limite = True
            break

        tag_prev = "EN_BD" if item["tiene_fila"] else ("DUP_PREVIO" if item["maximas_previas"] > 0 else "0_MAXIMAS")
        print(f"\n  🔎 [{idx}/{len(pendientes)}] Sentencia N° {item['numero']} del {item['fecha']} ({tag_prev})...", end=" ")

        try:
            estado, detalle = _procesar_objetivo(
                conn, session, day_cache, client, primary, fallback, item
            )
        except LimiteDiarioExcedidoError as exc:
            print(f"\n  🛑 {exc}")
            marcar_estado_auditoria(conn, item["archivo"], "ERROR", str(exc))
            limite_diario = True
            break

        marcar_estado_auditoria(conn, item["archivo"], estado, detalle)
        conteo[estado] = conteo.get(estado, 0) + 1
        if estado in ("CORREGIDA", "ELIMINADA", "INSERTADA"):
            hubo_cambios_bd = True

        iconos = {
            "MANTENIDA": "✔",
            "CORREGIDA": "📝",
            "ELIMINADA": "🗑️",
            "INSERTADA": "✅",
            "CONFIRMADA_VACIA": "➖",
            "OMITIDA": "⏭️",
            "ERROR": "⚠",
        }
        print(f"{iconos.get(estado, '•')} {estado} — {detalle}")
        time.sleep(1.5)

    restantes = obtener_pendientes(conn, modo="todos")
    if not restantes and not limite_diario and not tiempo_limite:
        guardar_control(conn, CLAVE_AUDITORIA_35_COMPLETADA, "1")
        print("\n🏁 Auditoría completa de Gemini 3.5 finalizada al 100%.")
    else:
        print(f"\n📌 Quedan {len(restantes)} sentencia(s) pendiente(s) (puedes volver a ejecutar para continuar).")

    total_ext, sent_unicas = count_sentencias(conn)
    print("\n" + "=" * 60)
    print("  RESUMEN DE AUDITORÍA GEMINI 3.5")
    print("=" * 60)
    for k in ("MANTENIDA", "CORREGIDA", "ELIMINADA", "INSERTADA", "CONFIRMADA_VACIA", "OMITIDA", "ERROR"):
        print(f"  • {k:<18}: {conteo[k]}")
    print(f"  📋 Total extractos en BD: {total_ext} ({sent_unicas} sentencias únicas)")
    client.print_usage_summary()

    if hubo_cambios_bd or not os.path.exists(CSV_PATH):
        export_csv(conn)
    else:
        print("\nℹ️  Sin cambios en extractos durante este lote; CSV sin necesidad de reexportar.")

    conn.close()
    print("\n✅ Auditoría finalizada.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
