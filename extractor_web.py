#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Extractor Web de Jurisprudencia – Sala de Casación Penal del TSJ
=================================================================
Descarga sentencias publicadas en el sitio web del Tribunal Supremo de Justicia
(https://www.tsj.gob.ve/es/web/tsj/decisiones#5) y extrae MÁXIMAS JURÍDICAS
(extractos relevantes de redacción original de la Sala) mediante Google Gemini.

Características:
  - Extracción directa vía API JSON del portal TSJ (Liferay) y descarga HTML
    desde historico.tsj.gob.ve.
  - Extracción exclusiva de MÁXIMAS doctrinales y ratio decidendi redactadas
    originariamente por la Sala en cada sentencia (omite citas textuales ajenas).
  - Seguimiento incremental automático: recuerda la última fecha procesada y
    en ejecuciones posteriores solo revisa fechas nuevas a partir de ella.
  - Por defecto (primera ejecución): procesa todas las sentencias de OCTUBRE 2026.
  - Tabla de seguimiento de bloques (estado_bloques) para pausar y reanudar.
  - Compatible con la base de datos común 'jurisprudencia_ia.db' y el visor_web.py.

Uso:
    python extractor_web.py                    # Modo automático (Octubre la 1ª vez; luego fechas nuevas)
    python extractor_web.py --mes 10           # Procesa un mes específico (ej: 10 u octubre)
    python extractor_web.py --fecha 23/10/2026 # Procesa un solo día específico
    python extractor_web.py --desde 01/10/2026 # Procesa desde una fecha en adelante
    python extractor_web.py --todas            # Procesa todas las fechas publicadas del año
    python extractor_web.py --historico        # Ejecuta revisión histórica (recursos de interpretación 2000-09/2026)
    python extractor_web.py --reset-fecha      # Reinicia el registro de última fecha actual a cero
    python extractor_web.py --reset-historico  # Reinicia el registro de fecha histórica a cero
    python extractor_web.py --reprocesar-todo  # Reprocesa bloques previamente completados
"""

import json
import os
import re
import csv
import sqlite3
import sys
import time
import functools
import difflib
import unicodedata
from datetime import datetime, date
from urllib.parse import quote

# Forzar flush en todos los print para ver progreso en tiempo real en consola
print = functools.partial(print, flush=True)

try:
    import requests
    from bs4 import BeautifulSoup
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    print("=" * 60)
    print("⚠  Faltan dependencias. Instálalas con:")
    print("   pip install requests beautifulsoup4 urllib3")
    print("=" * 60)
    sys.exit(1)

from drive_sync import sync_csv_to_drive
from llm_client import (
    LimiteDiarioExcedidoError,
    PREFERRED_GEMINI_MODELS,
    PREFERRED_NVIDIA_MODELS,
    PREFERRED_OPENROUTER_MODELS,
    init_client as _init_llm_client,
    select_model,
)

# ─── Configuración General ───────────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "jurisprudencia_ia.db")
CSV_PATH = os.path.join(BASE_DIR, "reporte_jurisprudencia.csv")

API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY", "").strip()

# Modelos en orden de preferencia
PREFERRED_MODELS = list(PREFERRED_GEMINI_MODELS)
OPENROUTER_MODELS = list(PREFERRED_OPENROUTER_MODELS)
NVIDIA_MODELS = list(PREFERRED_NVIDIA_MODELS)

CHUNK_SIZE = 25_000
CHUNK_OVERLAP = 3_000

# ─── Configuración de Sala TSJ ────────────────────────────────────────────────
SALA_ID = "003"           # Sala de Casación Penal en Liferay
SALA_DIR = "scp"          # Subdirectorio en historico.tsj.gob.ve
SALA_NOMBRE = "Sala de Casación Penal"
ANO_DEFAULT = "2026"

# ─── Modo Actual vs. Modo Histórico (Recursos de Interpretación 2000–09/2026) ─
FECHA_HIST_INICIO = date(2000, 1, 19)
FECHA_HIST_FIN = date(2026, 9, 30)
FECHA_ACTUAL_INICIO = date(2026, 10, 1)
CLAVE_CONTROL_ACTUAL = f"ultima_fecha_procesada_{SALA_ID}"
CLAVE_CONTROL_HIST = f"ultima_fecha_historica_interp_{SALA_ID}"
CLAVE_HIST_COMPLETADO = f"historico_interp_completado_{SALA_ID}"
HIST_BLOQUE_PREFIJO = "TSJ_Web_SCP_RI_"
HIST_MAX_DIAS_POR_RUN = 3000
HIST_MAX_MINUTOS_POR_RUN = 140

# ─── Endpoints API TSJ (Liferay) ─────────────────────────────────────────────
TSJ_BASE = "https://www.tsj.gob.ve/es/decisiones"
TSJ_HISTORICO_BASE = "https://historico.tsj.gob.ve/decisiones"

# Endpoint para listar días con sentencias publicadas de un año y sala
API_LIST_DAYS = (
    "{base}?p_p_id=displaySentencias_WAR_NoticiasTsjPorlet612"
    "&p_p_lifecycle=2&p_p_state=normal&p_p_mode=view"
    "&p_p_cacheability=cacheLevelPage"
    "&server%5Bendpoint%5D=%2Fservices%2FWSDecision.HTTPEndpoint"
    "&server%5Bmethod%5D=%2FlistDayByAnoSala"
    "&SALA={sala_id}&ANO={ano}"
)

# Endpoint para listar las sentencias de una fecha específica
API_LIST_DECISIONS = (
    "{base}?p_p_id=displayListaDecision_WAR_NoticiasTsjPorlet612"
    "&p_p_lifecycle=2&p_p_state=normal&p_p_mode=view"
    "&p_p_cacheability=cacheLevelPage"
    "&server%5Bendpoint%5D=%2Fservices%2FWSDecision.HTTPEndpoint"
    "&server%5Bmethod%5D=%2FlistDecisionByFechaSala"
    "&FECHA={fecha_encoded}&SALA={sala_id}"
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "es-VE,es;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://www.tsj.gob.ve/es/web/tsj/decisiones",
}

MESES_MAP = {
    "1": 1, "01": 1, "enero": 1,
    "2": 2, "02": 2, "febrero": 2,
    "3": 3, "03": 3, "marzo": 3,
    "4": 4, "04": 4, "abril": 4,
    "5": 5, "05": 5, "mayo": 5,
    "6": 6, "06": 6, "junio": 6,
    "7": 7, "07": 7, "julio": 7,
    "8": 8, "08": 8, "agosto": 8,
    "9": 9, "09": 9, "septiembre": 9, "setiembre": 9,
    "10": 10, "octubre": 10, "oct": 10,
    "11": 11, "noviembre": 11, "nov": 11,
    "12": 12, "diciembre": 12, "dic": 12,
}


# ─── Inicialización de Proveedores IA ────────────────────────────────────────
def init_client():
    """Crea e inicializa el cliente multi-proveedor (Gemini + OpenRouter + NVIDIA NIM)."""
    return _init_llm_client(
        gemini_models=PREFERRED_MODELS,
        openrouter_models=OPENROUTER_MODELS,
        nvidia_models=NVIDIA_MODELS,
        inline_gemini_key=API_KEY,
        inline_openrouter_key=OPENROUTER_API_KEY,
        inline_nvidia_key=NVIDIA_API_KEY,
        timeout_ms=180000,
    )


# ─── Consultas a la API del TSJ ──────────────────────────────────────────────
def parse_fecha(f_str):
    """Convierte cadena de fecha a objeto date."""
    if not f_str:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(f_str.strip(), fmt).date()
        except Exception:
            pass
    return None


def obtener_dias_publicados(session, sala_id=SALA_ID, ano=ANO_DEFAULT):
    """
    Consulta la API del TSJ para obtener todos los días con sentencias publicadas
    para la sala y año indicados.
    Retorna lista ordenada cronológicamente de dicts.
    """
    url = API_LIST_DAYS.format(base=TSJ_BASE, sala_id=sala_id, ano=ano)
    try:
        resp = session.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        print(f"  ⚠ Error consultando días publicados del TSJ: {e}")
        return []

    dias_raw = data.get("coleccion", {}).get("DIA", [])
    if isinstance(dias_raw, dict):
        dias_raw = [dias_raw]

    dias = []
    for d in dias_raw:
        fecha_str = d.get("FECHA", "").strip()
        f_dt = parse_fecha(fecha_str)
        if not f_dt:
            continue
        try:
            cuantas = int(d.get("CUANTAS", "0"))
        except ValueError:
            cuantas = 0

        dias.append({
            "fecha": fecha_str,
            "fecha_dt": f_dt,
            "cuantas": cuantas,
            "mes_nombre": d.get("NOMBREMES", "").strip(),
            "mes_num": int(d.get("NUMEROMES", f_dt.month)),
            "dia": d.get("DIA", "").strip(),
        })

    # Ordenar cronológicamente
    dias.sort(key=lambda x: x["fecha_dt"])
    return dias


def listar_sentencias_por_fecha(session, fecha_str, sala_id=SALA_ID, return_ok=False):
    """
    Consulta la API JSON del portal Liferay para obtener la lista de
    sentencias publicadas en una fecha y sala específicas.
    Si return_ok=True, devuelve (sentencias, consulta_exitosa).
    """
    fecha_encoded = quote(fecha_str, safe="")
    url = API_LIST_DECISIONS.format(
        base=TSJ_BASE, fecha_encoded=fecha_encoded, sala_id=sala_id
    )

    last_err = None
    data = None
    for intento in range(1, 4):
        try:
            resp = session.get(url, headers=HEADERS, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            break
        except requests.RequestException as e:
            last_err = f"Error consultando API del TSJ para {fecha_str}: {e}"
        except json.JSONDecodeError:
            last_err = f"Respuesta no es JSON válido para {fecha_str}"
        if intento < 3:
            time.sleep(2)

    if data is None:
        print(f"    ⚠ {last_err}")
        return ([], False) if return_ok else []

    coleccion = data.get("coleccion") or {}
    if not isinstance(coleccion, dict):
        coleccion = {}
    sentencias_raw = coleccion.get("SENTENCIA", [])
    if isinstance(sentencias_raw, dict):
        sentencias_raw = [sentencias_raw]
    elif not isinstance(sentencias_raw, list):
        sentencias_raw = []

    def _campo_texto(registro, clave, default=""):
        val = registro.get(clave)
        if isinstance(val, (str, int, float)) and not isinstance(val, bool):
            texto = str(val).strip()
            return texto if texto else default
        return default

    sentencias = []
    for s in sentencias_raw:
        if not isinstance(s, dict):
            continue
        nombre_doc = _campo_texto(s, "SSENTNOMBREDOC")
        if not nombre_doc or nombre_doc.lower() in ("null", "none", "-"):
            continue

        match = re.match(
            r"(\d+)-(\d+)-(\d+)-(\d{4})-(.+?)\.HTML?",
            nombre_doc, re.IGNORECASE
        )
        raw_num_api = _campo_texto(s, "SSENTNUMERO")
        if match:
            numero = match.group(2)
            expediente = match.group(5)
        elif raw_num_api and raw_num_api.lower() not in ("null", "none", "-"):
            numero = raw_num_api
            expediente = _campo_texto(s, "SSENTEXPEDIENTE", "?")
        else:
            match_old = re.match(r"^([A-Za-z]?-?\d+)-", nombre_doc)
            numero = match_old.group(1) if match_old else (_campo_texto(s, "SSENTID", "?") or "?")
            expediente = _campo_texto(s, "SSENTEXPEDIENTE", "?")

        if numero.isdigit():
            numero = numero.lstrip("0") or "0"

        nombre_mes = _campo_texto(s, "NOMBREMES").lower()
        sala_dir = _campo_texto(s, "SSALADIR", SALA_DIR).lower()
        doc_url = f"{TSJ_HISTORICO_BASE}/{sala_dir}/{quote(nombre_mes, safe='')}/{quote(nombre_doc, safe='().-_~')}"

        sentencias.append({
            "numero": numero,
            "fecha": fecha_str,
            "url": doc_url,
            "expediente": expediente,
            "ponente": _campo_texto(s, "SPONENOMBRE"),
            "procedimiento": _campo_texto(s, "SPROCDESCRIPCION"),
            "partes": _campo_texto(s, "SSENTPARTES"),
            "decision_resumen": _campo_texto(s, "SSENTDECISION"),
            "archivo": nombre_doc,
        })

    return (sentencias, True) if return_ok else sentencias


def descargar_texto_sentencia(session, url, return_status=False):
    """
    Descarga y extrae el texto completo de una sentencia desde historico.tsj.gob.ve.
    Si return_status=True, devuelve (texto, status_code).
    """
    last_err = None
    last_status = 0
    for intento in range(1, 4):
        try:
            resp = session.get(url, headers={
                "User-Agent": HEADERS["User-Agent"],
                "Accept": "text/html,application/xhtml+xml,*/*",
            }, timeout=(10, 30))
            status_code = resp.status_code
            last_status = status_code
            resp.raise_for_status()

            resp.encoding = resp.apparent_encoding or "latin-1"
            soup = BeautifulSoup(resp.text, "html.parser")

            # Eliminar elementos no textuales
            for tag in soup(["script", "style", "meta", "link"]):
                tag.decompose()

            # Priorizar contenedor de texto de Word si existe
            word_section = soup.find("div", class_="WordSection1")
            if word_section:
                text = word_section.get_text(separator="\n")
            else:
                body = soup.find("body")
                text = body.get_text(separator="\n") if body else soup.get_text(separator="\n")

            # Limpiar espacios en blanco excesivos
            lines = [line.strip() for line in text.splitlines()]
            text = "\n".join(line for line in lines if line)
            text = re.sub(r"[ \t]+", " ", text)
            text = re.sub(r"\n{3,}", "\n\n", text)

            cleaned = text.strip()
            return (cleaned, status_code) if return_status else cleaned

        except requests.RequestException as e:
            status_code = getattr(getattr(e, "response", None), "status_code", 0) or 0
            last_status = status_code
            last_err = e
            # No reintentar 4xx definitivos (ej. 404 / 410)
            if 400 <= status_code < 500:
                break
            if intento < 3:
                time.sleep(2)

    print(f"    ⚠ Error descargando sentencia: {last_err}")
    return ("", last_status) if return_status else ""


def extraer_ponente_de_texto(texto, ponente_api=""):
    """Extrae el ponente del texto de la sentencia si la API no lo entregó."""
    if ponente_api:
        return ponente_api
    match = re.search(
        r"[Pp]onente[:\s]+(?:Magistrad[oa]\s+)?(.+?)(?:\n|$)", texto
    )
    if match:
        return re.sub(r"\s+", " ", match.group(1).strip().strip("."))
    return ""


RE_ENCABEZADO_DECISION = re.compile(
    r"^(?:[IVXLCDM]+\s*[-.:]?\s*)?(?:DECISI[OÓ]N|DISPOSITIV[OA]|PARTE\s+DISPOSITIV[OA])$",
    re.IGNORECASE,
)
RE_DECISION_COMPACTA = re.compile(
    r"^(?:DECISI[OÓ]N|DISPOSITIV[OA]|PARTEDISPOSITIV[OA])$",
    re.IGNORECASE,
)
FRASES_CIERRE_DECISION = (
    "POR LAS RAZONES EXPUESTAS",
    "POR LAS RAZONES ANTES EXPUESTAS",
    "POR LAS RAZONES ANTERIORMENTE EXPUESTAS",
    "POR LAS RAZONES PRECEDENTEMENTE",
    "POR LOS MOTIVOS EXPUESTOS",
    "POR LOS MOTIVOS ANTES EXPUESTOS",
    "POR TODOS LOS RAZONAMIENTOS",
    "POR LOS RAZONAMIENTOS EXPUESTOS",
    "POR LOS RAZONAMIENTOS ANTES EXPUESTOS",
    "POR LOS RAZONAMIENTOS ANTERIORMENTE EXPUESTOS",
    "ADMINISTRANDO JUSTICIA EN NOMBRE DE LA REPÚBLICA",
)


def _es_encabezado_decision(lines, idx):
    """Detecta encabezados de DECISIÓN/DISPOSITIVO, incluidos títulos espaciados o partidos."""
    lu = lines[idx].upper()
    if RE_ENCABEZADO_DECISION.match(lu):
        return True
    if len(lu) <= 25 and RE_DECISION_COMPACTA.match(re.sub(r"\s+", "", lu)):
        return True
    if idx + 1 < len(lines) and len(lu) <= 20 and len(lines[idx + 1]) <= 20:
        comb_compact = re.sub(r"\s+", "", f"{lu}{lines[idx + 1].upper()}")
        if RE_DECISION_COMPACTA.match(comb_compact):
            return True
    return False


# ─── Aislamiento del Capítulo Decisorio ──────────────────────────────────────
def aislar_capitulo_decisorio(texto):
    """
    Aísla el capítulo decisorio de la sentencia, que corresponde al capítulo
    inmediatamente anterior a la 'DECISIÓN', 'DISPOSITIVO' o 'DISPOSITIVA'.

    En la estructura procesal de la Sala de Casación Penal del TSJ venezolano,
    este capítulo es aquel donde los Magistrados analizan el fondo, resuelven
    sobre la admisibilidad o inadmisibilidad, desestiman, declaran con o sin
    lugar, o decretan la nulidad del fallo, formulando las razones y máximas
    jurídicas originales de la Sala.

    Oリング omite los antecedentes fácticos, las transcripciones de escritos de las
    partes o jueces de instancia (capítulos iniciales) y el dispositivo resolutivo
    final.

    Retorna una tupla: (texto_capitulo, nombre_capitulo).
    """
    if not texto or len(texto) < 800:
        return texto, "TEXTO_COMPLETO"

    lines = [l.strip() for l in texto.splitlines() if l.strip()]
    total_l = len(lines)

    # 1. Localizar el inicio del capítulo final (DECISIÓN / DISPOSITIVO / DISPOSITIVA)
    # Se busca desde el final hacia arriba, dentro del último 65% del documento
    idx_final = -1
    min_search_idx = max(int(total_l * 0.35), 0)

    for i in range(total_l - 1, min_search_idx, -1):
        if _es_encabezado_decision(lines, i):
            if i > 0 and re.match(r"^[IVXLCDM]+$", lines[i - 1]):
                idx_final = i - 1
            else:
                idx_final = i
            break

    # Si no se encontró por título explícito, buscar la fórmula sacramental de cierre
    if idx_final == -1:
        for i in range(total_l - 1, min_search_idx, -1):
            l_u = lines[i].upper()
            if any(l_u.startswith(p) for p in FRASES_CIERRE_DECISION):
                idx_final = i
                break

    if idx_final == -1:
        # No se pudo ubicar el capítulo final con certeza
        return texto, "TEXTO_COMPLETO"

    # 2. Localizar el inicio del capítulo inmediatamente anterior (Ratio Decidendi de la Sala)
    # Se busca hacia atrás desde idx_final
    PATRON_TITULO = re.compile(
        r"^(?:[IVXLCDM]+\s*[-.:]\s*)?"
        r"(?:"
        r"CONSIDERACIONES(?:\s+PARA\s+DECIDIR|\s+DE\s+LA\s+SALA|\s+PREVIAS)?"
        r"|MOTIVACI[OÓ]N(?:\s+PARA\s+DECIDIR)?"
        r"|MOTIVOS?\s+PARA\s+DECIDIR"
        r"|FUNDAMENTOS?\s+PARA\s+DECIDIR"
        r"|FUNDAMENTOS?\s+DE\s+LA\s+SALA"
        r"|DE\s+LA\s+FUNDAMENTACI[OÓ]N(?:\s+DEL\s+RECURSO)?"
        r"|(?:DE\s+LA|SOBRE\s+LA)\s+ADMISIBILIDAD"
        r"|ADMISIBILIDAD\s+DE\s+LA\s+PRETENSI[OÓ]N"
        r"|(?:DE\s+LA|SOBRE\s+LA)\s+PROCEDENCIA(?:\s+DEL\s+AVOCAMIENTO)?"
        r"|(?:DE\s+LA|SOBRE\s+LA)\s+INTERPRETACI[OÓ]N(?:\s+.{0,45})?"
        r"|NULIDAD(?:\s+DE\s+OFICIO)?"
        r"|DEL\s+FONDO(?:\s+DEL\s+ASUNTO|\s+DE\s+LA\s+CONTROVERSIA)?"
        r"|JUICIO\s+DE\s+LA\s+SALA"
        r"|CRITERIO\s+DE\s+LA\s+SALA"
        r")$",
        re.IGNORECASE
    )

    RE_EXCLUIR = re.compile(
        r"(?:SOLICITUD|RECURRENTE|SOLICITANTE|DEFENSA|QUERELLA|ACUSACI[OÓ]N|DENUNCIA|ANTECEDENTES|HECHOS|COMPETENCIA)",
        re.IGNORECASE
    )

    idx_inicio = -1
    titulo = ""

    # Estrategia 1: Buscar hacia atrás un encabezado temático explícito del análisis de la Sala
    for i in range(idx_final - 1, 0, -1):
        l = lines[i]
        if len(l) > 80:
            continue
        if re.match(r"^V\s*-\s*\d+", l, re.IGNORECASE):
            continue

        sig = lines[i + 1] if i + 1 < idx_final and len(lines[i + 1]) < 60 else ""
        combinada = f"{l} {sig}".strip()

        # Si l es un número romano solo (ej: "VI") y la siguiente es el título
        if re.match(r"^[IVXLCDM]+$", l):
            if PATRON_TITULO.match(sig) and not RE_EXCLUIR.search(sig):
                idx_inicio = i
                titulo = f"{l} - {sig}"
                break
            sig2 = f"{sig} {lines[i + 2]}".strip() if i + 2 < idx_final and len(lines[i + 2]) < 60 else ""
            if PATRON_TITULO.match(sig2) and not RE_EXCLUIR.search(sig2):
                idx_inicio = i
                titulo = f"{l} - {sig2}"
                break

        if l.islower():
            continue

        # Título directo en una línea o combinado en 2 líneas
        if PATRON_TITULO.match(combinada) and not RE_EXCLUIR.search(combinada):
            idx_inicio = i
            titulo = combinada
            if i > 0 and re.match(r"^[IVXLCDM]+$", lines[i - 1]):
                idx_inicio = i - 1
                titulo = f"{lines[i - 1]} - {combinada}"
            break
        elif PATRON_TITULO.match(l) and not RE_EXCLUIR.search(l):
            idx_inicio = i
            titulo = f"{l} {sig}" if sig and any(sig.upper().startswith(x) for x in ["PARA DECIDIR", "DE LA SALA", "PREVIAS", "DE OFICIO"]) else l
            if i > 0 and re.match(r"^[IVXLCDM]+$", lines[i - 1]):
                idx_inicio = i - 1
                titulo = f"{lines[i - 1]} - {titulo}"
            break

    # Estrategia 2: Si no hubo coincidencia temática explícita, buscar el número romano inmediatamente anterior
    if idx_inicio == -1:
        for i in range(idx_final - 1, 0, -1):
            l = lines[i]
            if len(l) > 80:
                continue
            if re.match(r"^V\s*-\s*\d+", l, re.IGNORECASE):
                continue

            # Romano solo
            if re.match(r"^[IVXLCDM]+$", l):
                sig = lines[i + 1] if i + 1 < idx_final and len(lines[i + 1]) < 80 else ""
                if not RE_EXCLUIR.search(sig):
                    idx_inicio = i
                    titulo = f"{l} - {sig}" if sig else l
                    break

            # Romano con título
            m_romano = re.match(r"^([IVXLCDM]+)\s*[-.:]\s*(.+)$", l)
            if m_romano:
                tit_posible = m_romano.group(2)
                if not RE_EXCLUIR.search(tit_posible):
                    idx_inicio = i
                    titulo = l
                    break

    # 3. Validar y construir el texto aislado
    if idx_inicio != -1 and idx_inicio < idx_final:
        cap_lineas = lines[idx_inicio:idx_final]
        texto_cap = "\n".join(cap_lineas).strip()
        if len(texto_cap) >= 400:
            return texto_cap, titulo

    # Fallback seguro: si no se detectó el encabezado del capítulo previo,
    # pero sí el de la DECISIÓN, tomamos el bloque inmediatamente anterior a la decisión
    if idx_final > 0:
        texto_previo = "\n".join(lines[:idx_final]).strip()
        if len(texto_previo) >= 400:
            return texto_previo, "SECCIÓN_PREVIA_A_DECISIÓN"

    return texto, "TEXTO_COMPLETO"


# ─── Chunking ────────────────────────────────────────────────────────────────
def chunk_text(text, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    """Divide texto en fragmentos con solapamiento."""
    if len(text) <= size:
        return [text]
    chunks = []
    step = size - overlap
    for i in range(0, len(text), step):
        chunks.append(text[i : i + size])
        if i + size >= len(text):
            break
    return chunks


# ─── Clasificación de Tipo de Decisión y Pauta de Máximas ────────────────────
def clasificar_pauta_decision(info, texto=""):
    """
    Determina la categoría de la decisión y la pauta de extracción de máximas
    según las reglas establecidas:
      1. Extradiciones: No tomar nada (0 máximas).
      2. Inadmisible o Desestimado: Tomar como máximo una (1) máxima.
      3. Con Lugar o Nulidad (incluye nulidad de oficio): Tomar entre 2 y 4 máximas.
      4. Otros: Pauta estándar (máximo 2 máximas).

    Retorna: (categoria, min_maximas, max_maximas, instruccion_prompt)
    """
    proc = (info.get("procedimiento") or "").lower()
    resumen = (info.get("decision_resumen") or "").lower()
    exp = (info.get("expediente") or "").upper()

    # 1. Extradición (omisión completa: 0 máximas)
    if (
        "extradici" in proc
        or exp.startswith("E")
        or "extradici" in resumen
        or "procedimiento de extradición" in (texto[:1200].lower() if texto else "")
    ):
        return (
            "EXTRADICION",
            0,
            0,
            "EXTRADICIÓN: No tomar ninguna máxima jurídica (0 máximas)."
        )

    # Texto complementario para análisis de fondo y dispositivo resolutivo
    corpus = resumen + " " + (texto[-4000:].lower() if texto else "")

    # 2. Con Lugar o Nulidad (incluye nulidad de oficio)
    patrones_con_lugar_nulidad = [
        "con lugar",
        "ha lugar",
        "de oficio la nulidad",
        "nulidad de oficio",
        "decreta de oficio",
        "decreta la nulidad",
        "anula de oficio",
        "declarar la nulidad",
        "se anula",
    ]
    es_con_lugar_o_nulidad = any(p in corpus for p in patrones_con_lugar_nulidad)

    # 3. Inadmisible o Desestimado
    patrones_inadmisible_desestimado = [
        "inadmisible",
        "inadmisibilidad",
        "desestima",
        "desestimado",
        "desestimar",
        "desestimación",
        "manifiestamente infundad",
    ]
    es_inadmisible_o_desestimado = any(p in corpus for p in patrones_inadmisible_desestimado)

    # Prevalencia: si la decisión decreta una nulidad o declara con lugar (incluso al desestimar
    # otra denuncia concurrente), se jerarquiza el pronunciamiento de fondo
    if es_con_lugar_o_nulidad:
        instruccion = (
            "PAUTA OBLIGATORIA DE CANTIDAD (DECISIÓN CON LUGAR O NULIDAD DE OFICIO):\n"
            "Esta sentencia declara CON LUGAR un recurso/solicitud o decreta de oficio una NULIDAD. "
            "Debes extraer ENTRE 2 Y 4 MÁXIMAS JURÍDICAS que desarrollen y motiven los criterios "
            "jurídicos de fondo sentados por la Sala."
        )
        return "CON_LUGAR_O_NULIDAD", 2, 4, instruccion

    if es_inadmisible_o_desestimado:
        instruccion = (
            "PAUTA OBLIGATORIA DE CANTIDAD (DECISIÓN INADMISIBLE O DESESTIMADA):\n"
            "Esta sentencia declara INADMISIBLE o DESESTIMA por infundado un recurso o solicitud. "
            "Debes tomar COMO MÁXIMO UNA (1) MÁXIMA JURÍDICA (únicamente el criterio doctrinal más "
            "relevante sobre la causal de inadmisibilidad o desestimación). Si no sienta doctrina "
            "relevante o solo aplica requisitos formales obvios, devuelve lista vacía []. "
            "BAJO NINGUNA CIRCUNSTANCIA extraigas más de una (1) máxima."
        )
        return "INADMISIBLE_O_DESESTIMADO", 0, 1, instruccion

    # Otros procedimientos ordinarios
    instruccion = (
        "PAUTA DE CANTIDAD:\n"
        "Extrae únicamente las máximas jurídicas necesarias y relevantes (máximo 2)."
    )
    return "ORDINARIO", 1, 2, instruccion


RE_NEG_NULIDAD = re.compile(
    r"\b(?:sin lugar|inadmisible|improcedente|niega|desestima|no procede|no ha lugar)\b"
    r"(?:(?![.;]|\b(?:decreta\w*|anula\w*|y\s+de\s+oficio|y\s+declara\w*|se\s+anula)\b).){0,80}"
    r"\b(?:nulidad|anulaci[oó]n|casaci[oó]n\s+de\s+oficio)\b",
    re.IGNORECASE,
)
RE_POS_DISPOSITIVO_NULIDAD = re.compile(
    r"\b(?:anula\w*|nulidad\w*|anulaci[oó]n|de\s+oficio\s+con\s+lugar|casaci[oó]n\s+de\s+oficio)\b",
    re.IGNORECASE,
)
RE_POS_CIERRE_NULIDAD = re.compile(
    r"(?:esta\s+sala\s+anula|de\s+oficio\s+la\s+nulidad|decreta(?:\s+de\s+oficio)?\s+la\s+nulidad|"
    r"declara(?:\s+de\s+oficio)?\s+la\s+nulidad|anula\s+de\s+oficio|de\s+oficio\s+anula|"
    r"se\s+anula|acarre[oó]\s+(?:la|su)\s+nulidad|produce\s+la\s+nulidad|casaci[oó]n\s+de\s+oficio)",
    re.IGNORECASE,
)


def _extraer_dispositivo_y_cierre(texto):
    """Aísla el bloque dispositivo de la sentencia y las líneas finales de motivación previas."""
    if not texto:
        return "", ""
    lines = [l.strip() for l in texto.splitlines() if l.strip()]
    total_l = len(lines)
    idx_final = -1
    min_idx = max(int(total_l * 0.35), 0)

    for i in range(total_l - 1, min_idx, -1):
        if _es_encabezado_decision(lines, i):
            idx_final = i
            break

    if idx_final == -1:
        for i in range(total_l - 1, min_idx, -1):
            lu = lines[i].upper()
            if any(lu.startswith(p) for p in FRASES_CIERRE_DECISION):
                idx_final = i
                break

    if idx_final == -1:
        return "", texto[-2500:]

    idx_fin_disp = len(lines)
    for j in range(idx_final + 1, len(lines)):
        lu = lines[j].upper()
        if any(p in lu for p in ("PUBLÍQUESE", "PUBLIQUESE", "DADA, FIRMADA", "DADA FIRMADA", "VOTO SALVADO")):
            idx_fin_disp = j
            break

    disp = " ".join(lines[idx_final:idx_fin_disp])
    cierre_prev = " ".join(lines[max(0, idx_final - 15):idx_final])
    return disp, cierre_prev


def es_sentencia_de_nulidad(decision_resumen, texto=""):
    """Determina si una sentencia declara o decreta efectivamente una nulidad."""
    dec = (decision_resumen or "").strip()
    disp, cierre_prev = _extraer_dispositivo_y_cierre(texto)
    dec_clean = RE_NEG_NULIDAD.sub("", dec)
    disp_clean = RE_NEG_NULIDAD.sub("", disp)
    cierre_clean = RE_NEG_NULIDAD.sub("", cierre_prev)

    if RE_POS_DISPOSITIVO_NULIDAD.search(dec_clean) or RE_POS_DISPOSITIVO_NULIDAD.search(disp_clean):
        return True
    if RE_POS_CIERRE_NULIDAD.search(cierre_clean):
        return True
    return False


def _norm_sin_acentos(texto):
    """Normaliza tildes y espacios manteniendo la puntuación para análisis sintáctico."""
    if not texto:
        return ""
    s = unicodedata.normalize("NFKD", str(texto)).encode("ascii", "ignore").decode("utf-8").lower()
    return re.sub(r"\s+", " ", s).strip()


RE_ES_RECURSO_INTERP = re.compile(
    r"\b(?:recurso|solicitud|pretension|demanda|accion)\s+"
    r"(?:extraordinari[oa]\s+|autonom[oa]\s+)?de\s+interpretacion\b"
)
RE_TRAMPA_PROCEDENTE_NEG = re.compile(
    r"\blo\s+procedente(?:\s+y\s+ajustado\s+a\s+derecho)?\s+es\s+declarar\s+"
    r"(?:inadmisible|iandmisible|improcedente|sin\s+lugar|no\s+ha(?:ber)?\s+lugar|incompetente|desestimad[oa])\b"
)
RE_NEG_INTERP_EXPLICITO = re.compile(
    r"\b(?:inadmisible|iandmisible|inadmisibilidad|improcedente|improcedencia|"
    r"sin\s+lugar|no\s+ha(?:ber)?\s+lugar|desestima\w*|incompetente|"
    r"declina\w*\s+la\s+competencia|no\s+es\s+competente|carece\s+de\s+competencia|"
    r"perdida\s+sobrevenida|decaimiento|homologa\w*\s+el\s+desistimiento|"
    r"no\s+hay\s+materia\s+sobre\s+la\s+cual\s+decidir|inoficioso|perencion)\b"
    r"(?:(?![.;]|\bsobreseimiento\b|\bincompatible\b|\bcasacion\s+interpuesto\s+por\b).){0,90}"
    r"\b(?:(?:recurso|solicitud|pretension|demanda|accion)\s+"
    r"(?:extraordinari[oa]\s+|autonom[oa]\s+)?de\s+interpretacion|consulta\s+formulada)\b"
)
RE_NEG_INTERP_INVERSO = re.compile(
    r"\b(?:recurso|solicitud|pretension|demanda|accion)\s+"
    r"(?:extraordinari[oa]\s+|autonom[oa]\s+)?de\s+interpretacion\b"
    r"(?:(?![.;]).){0,90}"
    r"\b(?:inadmisible|iandmisible|improcedente|sin\s+lugar|no\s+ha(?:ber)?\s+lugar|desestimad[oa])\b"
)
RE_NEG_CORTO = re.compile(
    r"^\s*(?:se\s+)?(?:declara\s+|declarar\s+)?(?:inadmisible|iandmisible|improcedente|sin\s+lugar|no\s+ha(?:ber)?\s+lugar|incompetente)\b"
)
RE_POS_INTERP_DECLARA = re.compile(
    r"\b(?:declara|declarar|se\s+declara)\s+(?:con\s+lugar|ha\s+lugar|procedente|admisible)\b"
    r"[^.;]{0,80}"
    r"\b(?:recurso|solicitud|pretension|demanda|accion)\s+"
    r"(?:extraordinari[oa]\s+|autonom[oa]\s+)?de\s+interpretacion\b"
)
RE_POS_INTERP_RESUELTA = re.compile(
    r"(?:(?:declara|declarar|queda(?:ndo)?(?:\s+en\s+estos\s+terminos)?)\s+resuelt[oa]\s+"
    r"(?:la\s+pretension|la\s+solicitud|el\s+recurso|la\s+demanda)"
    r"(?:\s+con\s+ocasion\s+al\s+recurso)?\s+de\s+interpretacion"
    r"|queda\s+expuesto\s+el\s+criterio\s+de\s+la\s+sala\s+de\s+casacion\s+penal"
    r"[^.;]{0,60}\brecurso\s+de\s+interpretacion\b)"
)
RE_POS_INTERP_ARTICULO = re.compile(
    r"(?:proced(?:e|emos|er|iendose)\s+(?:en\s+consecuencia\s+)?(?:a\s+interpretar|al\s+analisis\s+e\s+interpretacion)"
    r"|habiendose\s+procedido\s+en\s+consecuencia\s+al\s+analisis\s+e\s+interpretacion"
    r"|(?:^|[.;:]\s*)(?:(?:primero|segundo|tercero)\s*:\s*)?interpreta\s+"
    r"(?:el\s+contenido\s+y\s+alcance\s+de\s+)?(?:el|los|la|las)\s+articulos?"
    r"|amplia\s+el\s+criterio\s+jurisprudencial[^.;]{0,50}\barticulos?\b)"
)
RE_SOLO_ADMISION_TRAMITE = re.compile(
    r"\b(?:ordena\s+notificar\s+al\s+fiscal|fija(?:r)?\s+la?\s+audiencia|"
    r"juzgado\s+de\s+sustanciacion|para\s+su\s+tramitacion|emplaza\w*|"
    r"admite\s+cuanto\s+ha\s+lugar\s+en\s+derecho|se\s+admite\s+a\s+tramite)\b"
)


def es_candidata_recurso_interpretacion(info):
    """
    Filtro previo ligero sobre metadatos de la API TSJ para descartar decisiones
    que claramente no son recursos de interpretación sin descargar su HTML.
    """
    proc_n = _norm_sin_acentos(info.get("procedimiento") or "")
    resumen_n = _norm_sin_acentos(info.get("decision_resumen") or "")
    exp_u = (info.get("expediente") or "").strip().upper()

    if "extradici" in proc_n or exp_u.startswith("E") or "extradici" in resumen_n:
        return False

    if "interpretaci" in proc_n:
        return True

    if re.match(r"^(?:RI\d|I\d{2}-)", exp_u):
        return True

    resumen_sin_erronea = re.sub(r"\berronea\s+interpretacion\b", "", resumen_n)
    if "interpretaci" in resumen_sin_erronea:
        return True

    if re.search(r"\binterpreta\s+(?:el|los|la|las)\s+articulos?\b", resumen_n):
        return True

    if proc_n in ("", "-", "sin especificar", "otros", "otro") and resumen_n in ("", "-"):
        return True

    return False


def es_recurso_interpretacion_procedente(info, texto=""):
    """
    Determina si la sentencia corresponde a un recurso de interpretación declarado
    con lugar, procedente o admisible en el que la Sala efectivamente procede a
    interpretar el artículo solicitado.
    """
    proc_n = _norm_sin_acentos(info.get("procedimiento") or "")
    resumen_n = _norm_sin_acentos(info.get("decision_resumen") or "")
    exp_u = (info.get("expediente") or "").strip().upper()

    disp, cierre_prev = _extraer_dispositivo_y_cierre(texto)
    disp_n = _norm_sin_acentos(disp)
    cierre_n = _norm_sin_acentos(cierre_prev)
    head_n = _norm_sin_acentos(texto[:2500] if texto else "")

    es_proc_interp = (
        "interpretaci" in proc_n
        or bool(re.match(r"^(?:RI\d|I\d{2}-)", exp_u))
        or bool(RE_ES_RECURSO_INTERP.search(f"{resumen_n} {head_n} {disp_n} {cierre_n}"))
    )
    if not es_proc_interp:
        return False

    # Verificar rechazos explícitos de inadmisibilidad/improcedencia/incompetencia
    zonas_neg = [disp_n, resumen_n] if disp_n else [resumen_n, cierre_n]
    for z in zonas_neg:
        if z and (RE_NEG_INTERP_EXPLICITO.search(z) or RE_NEG_INTERP_INVERSO.search(z)):
            return False

    disp_clean = RE_TRAMPA_PROCEDENTE_NEG.sub("", disp_n)
    cierre_clean = RE_TRAMPA_PROCEDENTE_NEG.sub("", cierre_n)
    resumen_clean = RE_TRAMPA_PROCEDENTE_NEG.sub("", resumen_n)

    tiene_declara = any(RE_POS_INTERP_DECLARA.search(z) for z in (disp_clean, cierre_clean, resumen_clean) if z)
    tiene_resuelta = any(RE_POS_INTERP_RESUELTA.search(z) for z in (disp_clean, cierre_clean, resumen_clean) if z)
    tiene_articulo = any(RE_POS_INTERP_ARTICULO.search(z) for z in (disp_clean, cierre_clean, resumen_clean) if z)

    if resumen_n and RE_NEG_CORTO.search(resumen_n) and not (tiene_declara or tiene_resuelta or tiene_articulo):
        return False

    if not (tiene_declara or tiene_resuelta or tiene_articulo):
        return False

    # Descartar autos meramente interlocutorios de admisión a trámite sin interpretación de fondo
    if not (tiene_resuelta or tiene_articulo) and RE_SOLO_ADMISION_TRAMITE.search(disp_clean or cierre_clean):
        return False

    return True


def clasificar_pauta_historica(info, texto=""):
    """
    Pauta exclusiva del modo histórico (19/01/2000 – 30/09/2026):
      - Solo se procesan recursos de interpretación declarados con lugar,
        procedentes o admisibles en los que la Sala interprete el artículo solicitado.
      - Se extrae entre 1 y 2 máximas jurídicas como máximo por sentencia.
    """
    proc = (info.get("procedimiento") or "").lower()
    resumen = (info.get("decision_resumen") or "").lower()
    exp = (info.get("expediente") or "").upper()

    if (
        "extradici" in proc
        or exp.startswith("E")
        or "extradici" in resumen
        or "procedimiento de extradición" in (texto[:1200].lower() if texto else "")
    ):
        return ("EXTRADICION", 0, 0, "EXTRADICIÓN: No tomar ninguna máxima jurídica (0 máximas).")

    if not texto:
        return ("SIN_TEXTO", 0, 0, "")

    if not es_recurso_interpretacion_procedente(info, texto):
        return ("OMITIDA_NO_INTERPRETACION", 0, 0, "")

    instruccion = (
        "PAUTA OBLIGATORIA DE CANTIDAD (MODO HISTÓRICO - RECURSO DE INTERPRETACIÓN):\n"
        "Esta sentencia declara CON LUGAR, PROCEDENTE o ADMISIBLE un recurso de interpretación "
        "y procede a interpretar el alcance y contenido del artículo solicitado. "
        "Debes extraer UNA O DOS (1 a 2) MÁXIMAS JURÍDICAS COMO MÁXIMO, enfocadas EXCLUSIVAMENTE "
        "en el criterio interpretativo sustantivo sentado por la Sala sobre la norma interpretada "
        "(su sentido, alcance, requisitos o aplicación). Omite fórmulas genéricas de admisibilidad "
        "y citas textuales de terceros. Si el fallo únicamente admite a trámite sin interpretar el "
        "artículo o declara inadmisible/improcedente/sin lugar el recurso, devuelve lista vacía []. "
        "BAJO NINGUNA CIRCUNSTANCIA extraigas más de dos (2) máximas."
    )
    return ("INTERPRETACION_HISTORICA", 1, 2, instruccion)


# ─── Clasificación Canónica para Filtro del Visor (`tipo_decision`) ──────────
TIPOS_DECISION_ORDEN = (
    "Recurso de Interpretación",
    "Nulidad / Nulidad de oficio",
    "Avocamiento",
    "Radicación",
    "Conflicto de Competencia",
    "Con Lugar",
    "Manifiestamente infundado (Desestimado)",
    "Inadmisible",
    "Sin Lugar",
    "Otros / Doctrina general",
)


def determinar_tipo_decision(info, texto=""):
    """
    Clasifica la sentencia en una categoría canónica de `TIPOS_DECISION_ORDEN`
    a partir de los metadatos oficiales de la API TSJ y, si está disponible,
    del dispositivo de la sentencia.
    """
    proc_n = _norm_sin_acentos(info.get("procedimiento") or "")
    resumen_raw = info.get("decision_resumen") or ""
    resumen_n = _norm_sin_acentos(resumen_raw)
    exp_u = (info.get("expediente") or "").strip().upper()

    disp, _ = _extraer_dispositivo_y_cierre(texto) if texto else ("", "")
    disp_n = _norm_sin_acentos(disp)
    corpus_dec = f"{resumen_n} {disp_n}".strip()

    resumen_sin_erronea = re.sub(r"\berronea\s+interpretacion\b", "", resumen_n)
    if (
        "interpretaci" in proc_n
        or re.match(r"^(?:RI\d|I\d{2}-)", exp_u)
        or RE_ES_RECURSO_INTERP.search(resumen_sin_erronea)
        or RE_ES_RECURSO_INTERP.search(disp_n)
        or re.search(r"\binterpreta\s+(?:el|los|la|las)\s+articulos?\b", resumen_n)
    ):
        return "Recurso de Interpretación"

    if es_sentencia_de_nulidad(resumen_raw, texto):
        return "Nulidad / Nulidad de oficio"

    if (
        "avocamiento" in proc_n
        or re.match(r"^A\d{2}-", exp_u)
        or "solicitud de avocamiento" in resumen_n
        or "avocamiento" in disp_n
    ):
        return "Avocamiento"

    if (
        "radicacion" in proc_n
        or re.match(r"^R\d{2}-", exp_u)
        or "radicacion" in resumen_n
        or "radicacion" in disp_n
    ):
        return "Radicación"

    if (
        "competencia" in proc_n
        or re.match(r"^CC\d", exp_u)
        or "conflicto de competencia" in resumen_n
        or "declara competente" in corpus_dec
        or "se declara competente" in corpus_dec
    ):
        return "Conflicto de Competencia"

    corpus_sin_neg = re.sub(r"\b(?:sin\s+lugar|no\s+ha(?:ber)?\s+lugar)\b", "", corpus_dec)
    if re.search(r"\bcon\s+lugar\b|(?<!\bno\s)\bha\s+lugar\b", corpus_sin_neg):
        return "Con Lugar"

    if "manifiestamente infundad" in corpus_dec or (
        re.search(r"\bdesestima\w*\b", corpus_dec)
        and "inadmisib" not in corpus_dec
        and "iandmisib" not in corpus_dec
    ):
        return "Manifiestamente infundado (Desestimado)"

    if "inadmisib" in corpus_dec or "iandmisib" in corpus_dec:
        return "Inadmisible"

    if re.search(r"\bsin\s+lugar\b|\bno\s+ha(?:ber)?\s+lugar\b|\bimprocedente\b", corpus_dec):
        return "Sin Lugar"

    return "Otros / Doctrina general"


def inferir_tipo_decision_por_texto(
    tema="", extracto="", contenido_citado="", enlace="", archivo_origen=""
):
    """
    Respaldo conservador para clasificar registros históricos o locales que no se
    encuentren en la API del TSJ, usando la URL oficial, tema, extracto y cita.
    """
    enlace_u = str(enlace or "").upper()
    tema_n = _norm_sin_acentos(tema)
    ext_n = _norm_sin_acentos(extracto)
    cit_n = _norm_sin_acentos(contenido_citado)
    texto_n = f"{tema_n} {ext_n}".strip()

    if re.search(r"-(?:RI\d|I\d{2}-)", enlace_u):
        return "Recurso de Interpretación"
    if re.search(r"-CC\d", enlace_u):
        return "Conflicto de Competencia"

    texto_sin_err = re.sub(r"\berronea\s+interpretacion\b", "", texto_n)
    if RE_ES_RECURSO_INTERP.search(texto_sin_err) or RE_ES_RECURSO_INTERP.search(cit_n):
        return "Recurso de Interpretación"

    texto_sin_neg_nul = RE_NEG_NULIDAD.sub("", f"{tema_n}. {ext_n}")
    if (
        re.search(
            r"\b(?:nulidad\s+absoluta|nulidad\s+de\s+oficio|decreta\s+la\s+nulidad|"
            r"declara\s+la\s+nulidad|anula\s+el\s+fallo|anula\s+la\s+sentencia|"
            r"anula\s+de\s+oficio|repone\s+la\s+causa)\b",
            texto_sin_neg_nul,
        )
        or tema_n.startswith("nulidad")
    ):
        return "Nulidad / Nulidad de oficio"

    if re.search(r"-A\d{2}-", enlace_u) or "avocamiento" in texto_n:
        return "Avocamiento"
    if re.search(r"-R\d{2}-", enlace_u) or "radicacion" in texto_n:
        return "Radicación"
    if "conflicto de competencia" in texto_n or "declara competente" in texto_n:
        return "Conflicto de Competencia"

    if "manifiestamente infundad" in texto_n or (
        re.search(r"\bdesestima\w*\b", texto_n) and "inadmisib" not in texto_n
    ):
        return "Manifiestamente infundado (Desestimado)"

    if (
        "inadmisibilidad del recurso" in tema_n
        or tema_n.startswith("inadmisib")
        or re.search(r"\b(?:declara|declarar|resulta)\s+inadmisible\b", texto_n)
    ):
        return "Inadmisible"

    if re.search(r"\bcon\s+lugar\b", re.sub(r"\bsin\s+lugar\b", "", texto_n)):
        return "Con Lugar"
    if re.search(r"\bsin\s+lugar\b", texto_n):
        return "Sin Lugar"

    return "Otros / Doctrina general"


# ─── Prompt de Extracción de Máximas ─────────────────────────────────────────
MAXIMAS_PROMPT = """Actúa como un experto en Derecho Procesal Penal venezolano.
Estás analizando el CAPÍTULO DECISORIO de una sentencia de la Sala de Casación Penal
del Tribunal Supremo de Justicia de Venezuela (la sección donde la Sala motiva y toma
la decisión de desestimar el recurso, declararlo inadmisible o admitirlo, decretar
una nulidad, etc., ubicada inmediatamente antes de la parte resolutiva/dispositiva).

Tu tarea es extraer las MÁXIMAS JURÍDICAS (extractos doctrinarios originales relevantes)
contenidas en este capítulo de decisión.

DEFINICIÓN DE MÁXIMA JURÍDICA:
Una máxima es un párrafo o conjunto de párrafos de la propia redacción de la
sentencia donde la Sala sienta un criterio jurídico relevante, una interpretación
normativa, un principio de derecho procesal/penal, ratio decidendi o doctrina.
Son textos ORIGINALES formulados por la Sala en esta decisión (no citas de
otras sentencias ni transcripciones de alegatos de las partes).

DATOS DE ESTA SENTENCIA:
- Número: {numero}
- Sala: Sala de Casación Penal
- Fecha: {fecha}
- Ponente: {ponente}

PAUTA OBLIGATORIA PARA ESTA SENTENCIA:
{instruccion_pauta}

Para cada máxima encontrada, devuelve un objeto JSON con estas claves:

- "numero": "{numero}" (siempre el número de esta sentencia)
- "sala": "Sala de Casación Penal"
- "fecha": "{fecha}"
- "tema": Materia o punto jurídico específico. Frase concisa de 2 a 8 palabras
  (ej: "Inadmisibilidad del recurso de casación", "Desestimación por manifiestamente infundado",
  "Falta de fundamentación fáctica", "Principio de intervención mínima", "Nulidad absoluta de oficio", etc.).
- "extracto": Resumen claro (3-5 líneas) del criterio jurídico expuesto por la Sala.
- "contenido_citado": Texto COMPLETO Y SUSTANTIVO de la máxima tal como la
  redactó la Sala. Debe ser un párrafo o conjunto de párrafos con contenido
  doctrinario suficientemente extenso y autónomo (mínimo 150 caracteres).
  NO incluyas encabezados procedimentales, citas textuales de terceros ni el dispositivo resolutivo.
- "ratificaciones": Si en esta máxima la Sala ratifica o reitera un criterio
  de sentencia(s) previa(s), indicar aquí (ej: "Ratifica a Sentencia N° 348
  del 25/06/2007"). Si no, dejar cadena vacía "".

REGLAS DE EXCLUSIÓN (MUY IMPORTANTE):
1. NO extraigas transcripciones de escritos del recurrente, denuncias, alegatos
   de las partes, ni actos de los tribunales de instancia.
2. NO extraigas la parte dispositiva del fallo (PRIMERO: ..., SEGUNDO: ...).
3. NO extraigas encabezados ni datos de identificación del expediente.
4. NO extraigas citas textuales de OTRAS sentencias (esas son citas ajenas, no máximas
   originarias de esta sentencia). Si la Sala transcribe párrafos entrecomillados o
   textuales de una sentencia anterior, eso NO es una máxima de esta decisión.
5. SÍ extrae párrafos donde la Sala establece CRITERIOS PROPIOS, interpreta
   normas, fija doctrina o razona jurídicamente el caso concreto.
6. Cada máxima debe tener al menos 150 caracteres de contenido sustantivo.

Devuelve ÚNICAMENTE un JSON válido: una lista de objetos.
NO incluyas texto adicional, explicaciones, markdown ni bloques de código.
Si no encuentras máximas válidas, devuelve: []

TEXTO DEL CAPÍTULO DECISORIO:
"""

def extract_maximas(client, primary_model, fallback_model, text_chunk,
                    numero, fecha, ponente, instruccion_pauta="", max_permitidas=0,
                    max_retries=4):
    """
    Envía el texto de una sentencia al cliente multi-proveedor para extraer máximas originales.
    Retorna (maximas_list, exito, error_msg).
    """
    prompt = MAXIMAS_PROMPT.format(
        numero=numero, fecha=fecha, ponente=ponente,
        instruccion_pauta=instruccion_pauta
    ) + text_chunk

    sentencias, ok, err = client.extract_json_list(
        prompt=prompt,
        preferred_label=primary_model,
        max_retries=max_retries,
    )
    if ok:
        if max_permitidas > 0 and len(sentencias) > max_permitidas:
            sentencias = sentencias[:max_permitidas]
        return sentencias, True, ""
    return [], False, err


# ─── Base de Datos y Seguimiento ─────────────────────────────────────────────
def asegurar_columnas_enlace(conn):
    """Agrega columnas de enlace oficial TSJ y tipo de decisión a `sentencias` si aún no existen."""
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(sentencias)")
    cols = {r[1] for r in cur.fetchall()}
    added = False
    if "enlace" not in cols:
        cur.execute("ALTER TABLE sentencias ADD COLUMN enlace TEXT DEFAULT ''")
        added = True
    if "enlace_estado" not in cols:
        cur.execute("ALTER TABLE sentencias ADD COLUMN enlace_estado TEXT DEFAULT ''")
        added = True
    if "tipo_decision" not in cols:
        cur.execute("ALTER TABLE sentencias ADD COLUMN tipo_decision TEXT DEFAULT ''")
        added = True
    if added:
        conn.commit()


def init_db():
    """Inicializa tablas en SQLite."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS sentencias (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            numero TEXT NOT NULL,
            sala TEXT NOT NULL,
            fecha TEXT,
            tema TEXT,
            extracto TEXT,
            contenido_citado TEXT,
            ratificaciones TEXT,
            archivo_origen TEXT,
            enlace TEXT DEFAULT '',
            enlace_estado TEXT DEFAULT '',
            tipo_decision TEXT DEFAULT ''
        )
    """)
    asegurar_columnas_enlace(conn)
    c.execute("CREATE INDEX IF NOT EXISTS idx_sentencias_num_sala ON sentencias(numero, sala)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS estado_bloques (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            archivo TEXT NOT NULL,
            bloque_idx INTEGER NOT NULL,
            total_bloques INTEGER NOT NULL,
            estado TEXT NOT NULL,
            sentencias_detectadas INTEGER DEFAULT 0,
            error_detalle TEXT,
            fecha_actualizacion TEXT,
            UNIQUE(archivo, bloque_idx)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS control_web (
            clave TEXT PRIMARY KEY,
            valor TEXT,
            fecha_actualizacion TEXT
        )
    """)
    conn.commit()
    return conn


def obtener_control(conn, clave, default=None):
    """Lee un valor de la tabla de control."""
    cur = conn.cursor()
    cur.execute("SELECT valor FROM control_web WHERE clave = ?", (clave,))
    r = cur.fetchone()
    return r[0] if r else default


def guardar_control(conn, clave, valor):
    """Guarda o actualiza un valor de control."""
    conn.cursor().execute(
        """
        INSERT INTO control_web (clave, valor, fecha_actualizacion)
        VALUES (?, ?, datetime('now', 'localtime'))
        ON CONFLICT(clave) DO UPDATE SET
            valor = excluded.valor,
            fecha_actualizacion = datetime('now', 'localtime')
        """,
        (clave, str(valor)),
    )
    conn.commit()


def normalizar_texto(texto):
    """Normaliza texto para comparación semántica."""
    if not texto:
        return ""
    texto = unicodedata.normalize("NFKD", str(texto)).encode("ascii", "ignore").decode("utf-8").lower()
    return re.sub(r"[^\w\s]", " ", texto).strip()


def son_mismo_tema(tema1, extracto1, tema2, extracto2, citado1="", citado2=""):
    """Evalúa si dos extractos corresponden al mismo tema."""
    c1 = normalizar_texto(citado1)
    c2 = normalizar_texto(citado2)
    if c1 and c2:
        if c1 in c2 or c2 in c1 or difflib.SequenceMatcher(None, c1, c2, autojunk=False).ratio() >= 0.65:
            return True

    t1 = normalizar_texto(tema1)
    t2 = normalizar_texto(tema2)
    e1 = normalizar_texto(extracto1)
    e2 = normalizar_texto(extracto2)

    if t1 and t2:
        sw = {"de","la","el","los","las","en","por","del","un","una","y","o","a","al","para","con","sobre"}
        p1 = set(t1.split()) - sw
        p2 = set(t2.split()) - sw
        rt = difflib.SequenceMatcher(None, t1, t2, autojunk=False).ratio()
        if rt >= 0.65 or (p1 and p2 and len(p1 & p2) >= min(len(p1), len(p2))):
            return True
        if rt < 0.45 and (not p1 or not p2 or not (p1 & p2)):
            return False

    if difflib.SequenceMatcher(None, e1, e2, autojunk=False).ratio() >= 0.55:
        return True

    pe1 = set(w for w in e1.split() if len(w) > 4)
    pe2 = set(w for w in e2.split() if len(w) > 4)
    if pe1 and pe2:
        j = len(pe1 & pe2) / len(pe1 | pe2)
        if j >= 0.45:
            return True
    return False


VALORES_VACIOS = {
    "", "sin cita", "sin cita textual", "sin cita textual expresa",
    "no aplica", "ninguno", "sin máxima", "sin contenido",
}

FRASES_INVALIDAS = [
    "sin cita", "omite la transcripcion", "omite la transcripción",
    "primero: competente",
]


def _extraer_anio(fecha_str):
    """Extrae el año de 4 dígitos desde una fecha en texto."""
    m = re.search(r"\b(19\d{2}|20\d{2})\b", str(fecha_str or ""))
    return m.group(1) if m else ""


def _son_misma_sentencia(num1, fecha1, num2, fecha2):
    """Compara identidad de sentencia por número y año (si ambos años son conocidos)."""
    n1 = str(num1 or "").lstrip("0") or "0"
    n2 = str(num2 or "").lstrip("0") or "0"
    if n1 != n2:
        return False
    a1 = _extraer_anio(fecha1)
    a2 = _extraer_anio(fecha2)
    if a1 and a2:
        return a1 == a2
    return True


def limpiar_y_validar_maxima(s, numero_esperado=""):
    """Normaliza y valida una máxima jurídica."""
    if not isinstance(s, dict):
        return None

    raw = str(s.get("numero", "")).replace(".", "").strip()
    num = raw.lstrip("0") or "0" if raw.isdigit() else raw
    if not num or num == "0" or not any(ch.isdigit() for ch in num):
        return None
    if numero_esperado and num != numero_esperado:
        num = numero_esperado

    sala = str(s.get("sala", SALA_NOMBRE)).strip() or SALA_NOMBRE
    citado = str(s.get("contenido_citado", "")).strip()

    if citado.lower() in VALORES_VACIOS or len(citado) < 150:
        return None
    if citado.endswith(":") or citado.endswith("[...]"):
        return None
    if any(f in citado.lower() for f in FRASES_INVALIDAS):
        return None

    # Ratificaciones
    rr = s.get("ratificaciones", "")
    if isinstance(rr, dict):
        pp = []
        if rr.get("ratifica_a"):
            pp.append(f"Ratifica a: {rr['ratifica_a']}")
        if rr.get("ratificada_por"):
            pp.append(f"Ratificada por: {rr['ratificada_por']}")
        rs = " | ".join(pp)
    else:
        rs = str(rr or "").strip()

    # Filtrar autorratificaciones
    if rs:
        sin_fechas = re.sub(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", "", rs)
        nums = re.findall(r"\b\d+\b", sin_fechas)
        if nums and set(nums) == {num}:
            rs = ""

    return {
        "numero": num,
        "sala": sala,
        "fecha": str(s.get("fecha", "")).strip(),
        "tema": str(s.get("tema", "")).strip(),
        "extracto": str(s.get("extracto", "")).strip(),
        "contenido_citado": citado,
        "ratificaciones": rs,
    }


def actualizar_ratificaciones_ratificada_por(texto_actual, nuevo_num, nueva_fecha):
    """
    Actualiza la cadena de ratificaciones para reflejar que el criterio fue ratificado
    por una nueva sentencia ('nuevo_num', 'nueva_fecha').

    Regla estricta:
      - Coloca como máximo DOS (2) sentencias ratificadoras.
      - La última ratificación SIEMPRE debe quedar en el segundo apartado.
    """
    nuevo_num_clean = str(nuevo_num).lstrip("0") or "0"

    parte_ratifica_a = ""
    m_a = re.search(r"(Ratifica\s+(?:a|la)\s+[^|]+)", texto_actual or "", re.I)
    if m_a:
        parte_ratifica_a = m_a.group(1).strip()

    ratifs_existentes = []
    m_por = re.search(r"Ratificada\s+(?:por|en)\s+(.+?)(?:$|\|)", texto_actual or "", re.I)
    if m_por:
        bloque = m_por.group(1)
        encontrados = re.findall(
            r"(?:Sentencias?|número|N[°ºo.]?|\b)\s*(\d+)(?:\s+(?:del?|de fecha)\s+([0-9/a-záéíóú\s]+?))?(?=\s*(?:y\s+|,\s*|$))",
            bloque, re.I
        )
        for num, f in encontrados:
            num_c = num.lstrip("0") or "0"
            f_c = f.strip() if f else ""
            if num_c != nuevo_num_clean and not any(r[0] == num_c for r in ratifs_existentes):
                ratifs_existentes.append((num_c, f_c))

    nueva_fecha_clean = str(nueva_fecha).strip() if nueva_fecha else ""
    ratifs_existentes.append((nuevo_num_clean, nueva_fecha_clean))

    # Mantener como máximo 2, quedando siempre la última en el segundo apartado
    if len(ratifs_existentes) > 2:
        ratifs_existentes = [ratifs_existentes[0], ratifs_existentes[-1]]

    if len(ratifs_existentes) == 1:
        n, f = ratifs_existentes[0]
        ftxt = f" del {f}" if f else ""
        parte_por = f"Ratificada por Sentencia N° {n}{ftxt}"
    else:
        n1, f1 = ratifs_existentes[0]
        n2, f2 = ratifs_existentes[1]
        f1txt = f" del {f1}" if f1 else ""
        f2txt = f" del {f2}" if f2 else ""
        parte_por = f"Ratificada por Sentencias N° {n1}{f1txt} y N° {n2}{f2txt}"

    if parte_ratifica_a:
        return f"{parte_ratifica_a} | {parte_por}"
    return parte_por


def es_misma_maxima_inter_sentencia(r_nuevo, fila_existente):
    """
    Determina si una máxima extraída de una nueva sentencia corresponde a un criterio/máxima
    que ya fue sentado en una sentencia previa existente en la base de datos.
    """
    ex_id, ex_num, ex_sala, ex_fecha, ex_tema, ex_ext, ex_cit, ex_ratif = fila_existente

    if _son_misma_sentencia(r_nuevo.get("numero", ""), r_nuevo.get("fecha", ""), ex_num, ex_fecha):
        return False

    num_ex = str(ex_num).lstrip("0") or "0"
    anio_ex = _extraer_anio(ex_fecha)

    # 1. Mención expresa en ratificaciones: "Ratifica a Sentencia N° X del ..."
    ratif_nueva = str(r_nuevo.get("ratificaciones", "") or "")
    if ratif_nueva:
        ratif_sin_fechas = re.sub(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", "", ratif_nueva)
        nums_ratif = [n.lstrip("0") for n in re.findall(r"\b\d+\b", ratif_sin_fechas)]
        anios_ratif = re.findall(r"\b(?:19\d{2}|20\d{2})\b", ratif_nueva)
        if num_ex in nums_ratif and (not anios_ratif or not anio_ex or anio_ex in anios_ratif):
            return True

    # 2. Contenido citado idéntico o muy similar
    c_nuevo = normalizar_texto(r_nuevo.get("contenido_citado", ""))
    c_ex = normalizar_texto(ex_cit)
    if c_nuevo and c_ex and len(c_nuevo) >= 120 and len(c_ex) >= 120:
        if c_nuevo in c_ex or c_ex in c_nuevo:
            return True
        ratio_citado = difflib.SequenceMatcher(None, c_nuevo, c_ex, autojunk=False).ratio()
        if ratio_citado >= 0.65:
            return True

    # 3. Tema idéntico y extracto con alta similitud
    t_nuevo = normalizar_texto(r_nuevo.get("tema", ""))
    t_ex = normalizar_texto(ex_tema)
    e_nuevo = normalizar_texto(r_nuevo.get("extracto", ""))
    e_ex = normalizar_texto(ex_ext)

    if t_nuevo and t_ex:
        ratio_tema = difflib.SequenceMatcher(None, t_nuevo, t_ex, autojunk=False).ratio()
        if ratio_tema >= 0.75:
            ratio_ext = difflib.SequenceMatcher(None, e_nuevo, e_ex, autojunk=False).ratio()
            if ratio_ext >= 0.60:
                return True

    return False


def insert_maximas(conn, maximas, archivo_origen, modo_historico=False, enlace="", tipo_decision=""):
    """
    Inserta o enriquece máximas en la base de datos.
    Aplica regla anti-duplicados entre sentencias distintas (diferenciando año):
    si la máxima ya existe en otra sentencia, no se inserta como fila nueva;
    si es posterior, actualiza la ratificación en el registro original, y si
    es un criterio duplicado en revisión histórica anterior, se ignora.
    """
    asegurar_columnas_enlace(conn)
    cur = conn.cursor()
    ins = upd = dup = 0
    enlace_limpio = str(enlace or "").strip()
    estado_enlace = "ENCONTRADO" if enlace_limpio else ""
    tipo_limpio = str(tipo_decision or "").strip()

    for s in maximas:
        r = limpiar_y_validar_maxima(s)
        if r is None:
            continue

        # ── 1) Buscar si coincide con la MISMA sentencia (mismo número, sala y año) ──
        cur.execute(
            "SELECT id, COALESCE(tema,''), extracto, contenido_citado, fecha, "
            "COALESCE(ratificaciones,''), COALESCE(enlace,''), COALESCE(tipo_decision,'') "
            "FROM sentencias WHERE numero=? AND sala=?",
            (r["numero"], r["sala"]),
        )
        existentes_misma_sentencia = [
            fila for fila in cur.fetchall()
            if _son_misma_sentencia(r["numero"], r["fecha"], r["numero"], fila[4])
        ]

        coincidente = None
        for fila in existentes_misma_sentencia:
            fid, et, ee, ec, ef, er, _enl, _td = fila
            if son_mismo_tema(r["tema"], r["extracto"], et, ee, r["contenido_citado"], ec):
                coincidente = fila
                break

        if coincidente is not None:
            # Enriquecer registro existente de la misma sentencia
            rid, xt, xe, xc, xf, xr, xenl, xtipo = coincidente
            xc = xc or ""; xe = xe or ""; xf = xf or ""; xr = xr or ""; xenl = xenl or ""; xtipo = xtipo or ""
            act = False
            nt, nc, ne, nf, nr, nenl, ntipo = xt, xc, xe, xf, xr, xenl, xtipo

            if r["tema"] and not xt:
                nt = r["tema"]; act = True
            cvalid = r["contenido_citado"] and r["contenido_citado"].lower() not in VALORES_VACIOS
            cvacio = not xc or xc.lower() in VALORES_VACIOS
            if cvalid and (cvacio or len(r["contenido_citado"]) > len(xc)):
                nc = r["contenido_citado"]; act = True
            if r["extracto"] and (len(r["extracto"]) > len(xe) or ("ratifica" in r["extracto"].lower() and "ratifica" not in xe.lower())):
                ne = r["extracto"]; act = True
            if r["fecha"] and ("sin fecha" in xf.lower() or not xf):
                nf = r["fecha"]; act = True
            if r["ratificaciones"] and len(r["ratificaciones"]) > len(xr):
                nr = r["ratificaciones"]; act = True
            if enlace_limpio and not xenl:
                nenl = enlace_limpio; act = True
            if tipo_limpio and not xtipo:
                ntipo = tipo_limpio; act = True

            if act:
                cur.execute(
                    "UPDATE sentencias SET tema=?,contenido_citado=?,extracto=?,"
                    "fecha=?,ratificaciones=?,archivo_origen=?,enlace=?,"
                    "enlace_estado=CASE WHEN ? != '' THEN 'ENCONTRADO' ELSE COALESCE(enlace_estado,'') END,"
                    "tipo_decision=? "
                    "WHERE id=?",
                    (nt, nc, ne, nf, nr, archivo_origen, nenl, nenl, ntipo, rid),
                )
                upd += 1
            else:
                dup += 1
            continue

        # ── 2) Buscar si esta máxima ya fue sentada en OTRA sentencia previa ──
        cur.execute(
            "SELECT id, numero, sala, fecha, COALESCE(tema,''), extracto, contenido_citado, "
            "COALESCE(ratificaciones,'') FROM sentencias WHERE sala = ?",
            (r["sala"],),
        )
        otras_sentencias = [
            fila for fila in cur.fetchall()
            if not _son_misma_sentencia(r["numero"], r["fecha"], fila[1], fila[3])
        ]

        precedente_coincidente = None
        for fila_otra in otras_sentencias:
            if es_misma_maxima_inter_sentencia(r, fila_otra):
                precedente_coincidente = fila_otra
                break

        if precedente_coincidente is not None:
            p_id, p_num, p_sala, p_fecha, p_tema, p_ext, p_cit, p_ratif = precedente_coincidente
            f_nueva_dt = parse_fecha(r["fecha"])
            f_ex_dt = parse_fecha(p_fecha)

            # Si el registro existente es más reciente (típico al revisar histórico 2000-2026)
            # o en modo histórico ya existe el criterio, ignorar el duplicado sin alterar cronología
            if (f_nueva_dt and f_ex_dt and f_nueva_dt < f_ex_dt) or modo_historico:
                print(f"\n      ⏭️ Criterio duplicado (ya existe en Sentencia N° {p_num} del {p_fecha}). Se ignora.")
                dup += 1
                continue

            nuevas_ratif = actualizar_ratificaciones_ratificada_por(
                p_ratif, r["numero"], r["fecha"]
            )
            cur.execute(
                "UPDATE sentencias SET ratificaciones = ? WHERE id = ?",
                (nuevas_ratif, p_id),
            )
            print(f"\n      🔗 Criterio preexistente en Sentencia N° {p_num}. Se actualizó ratificación: '{nuevas_ratif}'")
            upd += 1
            continue

        # ── 3) Es una máxima nueva original: Insertar nuevo registro ──
        cur.execute(
            "INSERT INTO sentencias (numero,sala,fecha,tema,extracto,"
            "contenido_citado,ratificaciones,archivo_origen,enlace,enlace_estado,tipo_decision) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (r["numero"], r["sala"], r["fecha"], r["tema"], r["extracto"],
             r["contenido_citado"], r["ratificaciones"], archivo_origen,
             enlace_limpio, estado_enlace, tipo_limpio),
        )
        ins += 1

    conn.commit()
    return ins, upd, dup


def guardar_estado_bloque(conn, archivo, bloque_idx, total, estado, n=0, err=""):
    conn.cursor().execute(
        "INSERT INTO estado_bloques (archivo,bloque_idx,total_bloques,estado,"
        "sentencias_detectadas,error_detalle,fecha_actualizacion) "
        "VALUES (?,?,?,?,?,?,datetime('now','localtime')) "
        "ON CONFLICT(archivo,bloque_idx) DO UPDATE SET "
        "estado=excluded.estado,sentencias_detectadas=excluded.sentencias_detectadas,"
        "error_detalle=excluded.error_detalle,fecha_actualizacion=datetime('now','localtime')",
        (archivo, bloque_idx, total, estado, n, err),
    )
    conn.commit()


def obtener_bloques_a_procesar(conn, archivo, total, reprocess=False):
    cur = conn.cursor()
    cur.execute("SELECT total_bloques FROM estado_bloques WHERE archivo=? LIMIT 1", (archivo,))
    prev = cur.fetchone()
    if reprocess or (prev and prev[0] != total):
        cur.execute("DELETE FROM estado_bloques WHERE archivo=?", (archivo,))
        conn.commit()
        return list(range(1, total + 1))
    cur.execute("SELECT bloque_idx FROM estado_bloques WHERE archivo=? AND estado='EXITOSO'", (archivo,))
    ok = {r[0] for r in cur.fetchall()}
    return [i for i in range(1, total + 1) if i not in ok]


def count_sentencias(conn):
    c = conn.cursor()
    c.execute("SELECT COUNT(*), COUNT(DISTINCT numero||'_'||sala||'_'||COALESCE(fecha,'')) FROM sentencias")
    return c.fetchone()


def export_csv(conn):
    """Exporta la tabla sentencias a CSV compatible con Excel."""
    asegurar_columnas_enlace(conn)
    cur = conn.cursor()
    cur.execute(
        "SELECT id,numero,sala,fecha,COALESCE(tema,''),extracto,contenido_citado,"
        "COALESCE(ratificaciones,''),archivo_origen,COALESCE(enlace,''),COALESCE(tipo_decision,'') "
        "FROM sentencias ORDER BY id"
    )
    rows = cur.fetchall()
    with open(CSV_PATH, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["ID","Número","Sala","Fecha","Tema / Punto Jurídico",
                     "Extracto (Resumen)","Contenido Citado (Textual)",
                     "Ratificaciones / Precedentes","Archivo Origen","Enlace TSJ","Tipo de Decisión"])
        w.writerows(rows)
    print(f"\n📊 CSV exportado: {CSV_PATH}  ({len(rows)} registros)")
    sync_csv_to_drive(CSV_PATH, quiet_if_unconfigured=True)


# ─── Determinación Inteligente de Fechas ─────────────────────────────────────
def _extraer_fecha_de_archivo(archivo):
    """Extrae (fecha_str, fecha_dt) de un identificador tipo TSJ_Web_SCP_X_DD-MM-YYYY."""
    m = re.search(r"(\d{2})[-/](\d{2})[-/](\d{4})", archivo or "")
    if not m:
        return None, None
    f_str = f"{m.group(1)}/{m.group(2)}/{m.group(3)}"
    f_dt = parse_fecha(f_str)
    if not f_dt:
        return None, None
    return f_str, f_dt


def _reactivar_404_actuales_pendientes(conn):
    """
    Reactiva sentencias recientes (>= 01/10/2026) que pudieron quedar marcadas como
    'Omitida: HTML 404' antes de que el TSJ publicara sus HTML definitivos.
    """
    c = conn.cursor()
    c.execute(
        "SELECT id, archivo FROM estado_bloques "
        "WHERE estado = 'EXITOSO' AND error_detalle = 'Omitida: HTML 404'"
    )
    ids_reactivar = []
    for row_id, arch in c.fetchall():
        _, f_dt = _extraer_fecha_de_archivo(arch)
        if f_dt and f_dt >= FECHA_ACTUAL_INICIO:
            ids_reactivar.append(row_id)

    if ids_reactivar:
        placeholders = ",".join("?" for _ in ids_reactivar)
        c.execute(
            f"UPDATE estado_bloques SET estado = 'ERROR', "
            f"error_detalle = 'HTML 404 pendiente (esperando publicación en TSJ)' "
            f"WHERE id IN ({placeholders})",
            ids_reactivar,
        )
        conn.commit()
        print(f"🔄 Se reactivaron {len(ids_reactivar)} sentencia(s) reciente(s) con HTML 404 previo para reintentar.")


def _obtener_pendientes_descarga_historicos(conn, prefijo_archivo=HIST_BLOQUE_PREFIJO):
    """
    Obtiene sentencias históricas (19/01/2000 – 30/09/2026) marcadas como
    'PENDIENTE_DESCARGA' para verificarlas al finalizar el barrido histórico.
    Retorna: (por_fecha: dict[fecha_str, set[archivo]], detalles: dict[archivo, error_detalle])
    """
    c = conn.cursor()
    c.execute(
        "SELECT archivo, COALESCE(error_detalle, '') FROM estado_bloques "
        "WHERE estado = 'PENDIENTE_DESCARGA'"
    )
    por_fecha = {}
    detalles = {}
    for arch, detalle in c.fetchall():
        if prefijo_archivo and not str(arch).startswith(prefijo_archivo):
            continue
        f_str, f_dt = _extraer_fecha_de_archivo(arch)
        if not f_dt or f_dt < FECHA_HIST_INICIO or f_dt > FECHA_HIST_FIN:
            continue
        por_fecha.setdefault(f_str, set()).add(arch)
        detalles[arch] = detalle
    return por_fecha, detalles


def _obtener_fechas_estado_bloques(conn, fecha_min=None, fecha_max=None, prefijo_archivo=None):
    """
    Lee de estado_bloques las fechas con errores activos y las completadas,
    filtradas opcionalmente al rango [fecha_min, fecha_max] y prefijo de archivo
    para no mezclar el seguimiento actual, el de nulidades y el de interpretación.
    """
    c = conn.cursor()
    c.execute("SELECT DISTINCT archivo FROM estado_bloques WHERE estado = 'ERROR'")
    fechas_con_error = set()
    for (arch,) in c.fetchall():
        if prefijo_archivo and not str(arch).startswith(prefijo_archivo):
            continue
        f_str, f_dt = _extraer_fecha_de_archivo(arch)
        if not f_dt:
            continue
        if fecha_min and f_dt < fecha_min:
            continue
        if fecha_max and f_dt > fecha_max:
            continue
        fechas_con_error.add(f_str)

    c.execute("SELECT archivo, min(estado) FROM estado_bloques GROUP BY archivo")
    completadas_por_fecha = {}
    for arch, min_est in c.fetchall():
        if min_est != "EXITOSO":
            continue
        if prefijo_archivo and not str(arch).startswith(prefijo_archivo):
            continue
        f_str, f_dt = _extraer_fecha_de_archivo(arch)
        if not f_dt:
            continue
        if fecha_min and f_dt < fecha_min:
            continue
        if fecha_max and f_dt > fecha_max:
            continue
        completadas_por_fecha[f_str] = completadas_por_fecha.get(f_str, 0) + 1

    return fechas_con_error, completadas_por_fecha


def determinar_dias_historicos(conn, session):
    """
    Determina los días pendientes del modo histórico (19/01/2000 – 30/09/2026)
    usando su propio cursor paralelo (`ultima_fecha_historica_interp_003`).
    Si ya concluyó el barrido principal y hay sentencias diferidas con estado
    'PENDIENTE_DESCARGA', programa la fase final de verificación de descargas.
    Retorna (dias_a_procesar, hay_mas_despues).
    """
    if obtener_control(conn, CLAVE_HIST_COMPLETADO) == "1":
        print("\n✨ La revisión histórica de recursos de interpretación (19/01/2000 – 30/09/2026) ya fue completada.")
        return [], False

    ultima_hist_str = obtener_control(conn, CLAVE_CONTROL_HIST)
    ultima_hist_dt = parse_fecha(ultima_hist_str) if ultima_hist_str else None
    fechas_con_error_hist, _ = _obtener_fechas_estado_bloques(
        conn, FECHA_HIST_INICIO, FECHA_HIST_FIN, prefijo_archivo=HIST_BLOQUE_PREFIJO
    )
    pendientes_descarga, _ = _obtener_pendientes_descarga_historicos(conn, prefijo_archivo=HIST_BLOQUE_PREFIJO)

    anio_inicio = FECHA_HIST_INICIO.year
    if ultima_hist_dt:
        anio_inicio = max(FECHA_HIST_INICIO.year, ultima_hist_dt.year)
    if fechas_con_error_hist:
        min_err_year = min(parse_fecha(f).year for f in fechas_con_error_hist if parse_fecha(f))
        anio_inicio = min(anio_inicio, max(FECHA_HIST_INICIO.year, min_err_year))

    print("\n" + "=" * 60)
    print("🕰️  MODO HISTÓRICO DE RESPALDO (SOLO RECURSOS DE INTERPRETACIÓN)")
    print("   Rango histórico: 19/01/2000 al 30/09/2026")
    print(f"   Cursor histórico actual: {ultima_hist_str or 'Inicio (19/01/2000)'}")
    print("   Regla: Recursos de interpretación con lugar/procedentes/admisibles · 1 a 2 máximas/sentencia")
    if fechas_con_error_hist:
        print(f"   🔄 Fechas históricas con error previo: {', '.join(sorted(fechas_con_error_hist))}")
    if pendientes_descarga:
        total_pend = sum(len(v) for v in pendientes_descarga.values())
        print(f"   🕒 Sentencias diferidas para verificar al cierre: {total_pend} en {len(pendientes_descarga)} fecha(s)")
    print("=" * 60)

    dias_hist_dict = {}
    hay_mas_despues = False

    for ano in range(anio_inicio, FECHA_HIST_FIN.year + 1):
        dias_ano = obtener_dias_publicados(session, SALA_ID, str(ano))
        for d in dias_ano:
            f_dt = d["fecha_dt"]
            if f_dt < FECHA_HIST_INICIO or f_dt > FECHA_HIST_FIN:
                continue
            f = d["fecha"]
            if f in fechas_con_error_hist or ultima_hist_dt is None or f_dt > ultima_hist_dt:
                dias_hist_dict[f] = d

        if len(dias_hist_dict) >= HIST_MAX_DIAS_POR_RUN:
            if ano < FECHA_HIST_FIN.year:
                hay_mas_despues = True
            break

    dias_finales = sorted(dias_hist_dict.values(), key=lambda x: x["fecha_dt"])
    if len(dias_finales) > HIST_MAX_DIAS_POR_RUN:
        dias_finales = dias_finales[:HIST_MAX_DIAS_POR_RUN]
        hay_mas_despues = True

    if dias_finales:
        print(f"\n📋 Días históricos en cola para esta ejecución ({len(dias_finales)} fecha(s)):")
        for d in dias_finales[:10]:
            tag = " (🔄 reintentando)" if d["fecha"] in fechas_con_error_hist else ""
            print(f"   • {d['fecha']} ({d['cuantas']} sentencias){tag}")
        if len(dias_finales) > 10:
            print(f"   ... y {len(dias_finales) - 10} fecha(s) más (hasta {dias_finales[-1]['fecha']}).")
        return dias_finales, hay_mas_despues

    # Fase 2: Barrido principal concluido → verificar descargas diferidas
    if pendientes_descarga:
        anios_pend = sorted({parse_fecha(f).year for f in pendientes_descarga if parse_fecha(f)})
        dias_por_fecha = {}
        for ano in anios_pend:
            for d in obtener_dias_publicados(session, SALA_ID, str(ano)):
                dias_por_fecha[d["fecha"]] = d

        dias_reintento = []
        for f in sorted(pendientes_descarga.keys(), key=parse_fecha):
            f_dt = parse_fecha(f)
            base_d = dict(dias_por_fecha.get(f) or {
                "fecha": f,
                "fecha_dt": f_dt,
                "cuantas": len(pendientes_descarga[f]),
                "mes_nombre": "",
                "mes_num": f_dt.month if f_dt else 0,
                "dia": str(f_dt.day) if f_dt else "",
            })
            base_d["solo_archivos"] = pendientes_descarga[f]
            dias_reintento.append(base_d)

        hay_mas_reintento = len(dias_reintento) > HIST_MAX_DIAS_POR_RUN
        if hay_mas_reintento:
            dias_reintento = dias_reintento[:HIST_MAX_DIAS_POR_RUN]

        total_pend = sum(len(d["solo_archivos"]) for d in dias_reintento)
        print(f"\n🔄 FASE DE VERIFICACIÓN POST-HISTÓRICO: {total_pend} sentencia(s) diferida(s) en {len(dias_reintento)} fecha(s):")
        for d in dias_reintento[:10]:
            print(f"   • {d['fecha']} ({len(d['solo_archivos'])} sentencia(s) por verificar)")
        if len(dias_reintento) > 10:
            print(f"   ... y {len(dias_reintento) - 10} fecha(s) más.")

        return dias_reintento, hay_mas_reintento

    print("\n✨ Revisión histórica (19/01/2000 – 30/09/2026) completada sin fechas pendientes.")
    return [], False


def determinar_dias_a_procesar(conn, session, args):
    """
    Determina qué fechas se deben procesar según argumentos o seguimiento dual:
      - Modo actual (desde 01/10/2026 en adelante): usa `ultima_fecha_procesada_003`.
      - Si no hay nuevas sentencias ni errores pendientes en el modo actual,
        activa automáticamente el modo histórico (19/01/2000 – 30/09/2026)
        usando su propio cursor `ultima_fecha_historica_003`.
    Retorna: (dias_a_procesar, modo_historico, hay_mas_historico)
    """
    # 1) Manejo de reinicios de control
    if "--reset-fecha" in args:
        conn.cursor().execute("DELETE FROM control_web WHERE clave = ?", (CLAVE_CONTROL_ACTUAL,))
        conn.commit()
        print("🔄 Se ha reiniciado el registro de última fecha actual.")

    if "--reset-historico" in args:
        conn.cursor().execute(
            "DELETE FROM control_web WHERE clave IN (?, ?)",
            (CLAVE_CONTROL_HIST, CLAVE_HIST_COMPLETADO),
        )
        conn.commit()
        print("🔄 Se ha reiniciado el registro de fecha histórica.")

    # Modo histórico forzado manualmente
    if "--historico" in args:
        dias_hist, hay_mas_hist = determinar_dias_historicos(conn, session)
        return dias_hist, True, hay_mas_hist

    anio_tope = max(int(ANO_DEFAULT), date.today().year)
    dias_publicados = []
    print("\n🌐 Consultando calendario de sentencias publicadas en el TSJ...")
    for ano in range(int(ANO_DEFAULT), anio_tope + 1):
        dias_ano = obtener_dias_publicados(session, SALA_ID, str(ano))
        dias_publicados.extend(dias_ano)

    dias_publicados.sort(key=lambda x: x["fecha_dt"])

    if not dias_publicados:
        print("⚠  No se pudieron obtener las fechas publicadas desde la API del TSJ.")
        return [], False, False

    print(f"📅 El portal del TSJ registra {len(dias_publicados)} días con sentencias desde {ANO_DEFAULT} para la {SALA_NOMBRE}.")

    # 2) Argumento explícito: --fecha DD/MM/AAAA
    if "--fecha" in args:
        idx = args.index("--fecha")
        if idx + 1 < len(args):
            f_target = args[idx + 1].strip()
            f_dt = parse_fecha(f_target)
            if f_dt and str(f_dt.year) != ANO_DEFAULT:
                dias_target_ano = obtener_dias_publicados(session, SALA_ID, str(f_dt.year))
                dias = [d for d in dias_target_ano if d["fecha"] == f_target]
            else:
                dias = [d for d in dias_publicados if d["fecha"] == f_target]
            if dias:
                print(f"🎯 Modo fecha específica: {f_target}")
                return dias, False, False
            print(f"⚠ La fecha {f_target} no tiene sentencias registradas en la API del TSJ.")
            if f_dt:
                return ([{"fecha": f_target, "fecha_dt": f_dt, "cuantas": 0, "mes_nombre": "", "mes_num": f_dt.month, "dia": str(f_dt.day)}], False, False)
            return [], False, False

    # 3) Argumento explícito: --mes MM / nombre
    if "--mes" in args:
        idx = args.index("--mes")
        if idx + 1 < len(args):
            m_arg = args[idx + 1].strip().lower()
            m_num = MESES_MAP.get(m_arg)
            if m_num:
                dias = [d for d in dias_publicados if d["mes_num"] == m_num]
                print(f"🎯 Modo mes específico: Mes {m_num} ({len(dias)} días encontrados)")
                return dias, False, False
            print(f"⚠ Mes no reconocido: {m_arg}")
            return [], False, False

    # 4) Argumento explícito: --desde DD/MM/AAAA
    if "--desde" in args:
        idx = args.index("--desde")
        if idx + 1 < len(args):
            d_str = args[idx + 1].strip()
            d_dt = parse_fecha(d_str)
            if d_dt:
                dias = [d for d in dias_publicados if d["fecha_dt"] >= d_dt]
                print(f"🎯 Modo rango: Desde {d_str} en adelante ({len(dias)} días a procesar)")
                return dias, False, False

    # 5) Argumento explícito: --todas
    if "--todas" in args or "--todo-el-ano" in args:
        print(f"🎯 Modo completo: Todas las fechas desde {ANO_DEFAULT} ({len(dias_publicados)} días)")
        return dias_publicados, False, False

    # 6) MODO AUTOMÁTICO (Actual >= Oct 2026) con transición a Histórico si está al día
    _reactivar_404_actuales_pendientes(conn)
    ultima_fecha_str = obtener_control(conn, CLAVE_CONTROL_ACTUAL)
    fechas_con_error, completadas_por_fecha = _obtener_fechas_estado_bloques(
        conn, fecha_min=FECHA_ACTUAL_INICIO
    )

    dias_a_procesar_dict = {}

    # A. Fechas actuales (>= Oct 2026) con errores activos
    for d in dias_publicados:
        if d["fecha_dt"] >= FECHA_ACTUAL_INICIO and d["fecha"] in fechas_con_error:
            dias_a_procesar_dict[d["fecha"]] = d

    # B. Fechas nuevas o iniciales (>= Oct 2026)
    if not ultima_fecha_str:
        dias_octubre = [d for d in dias_publicados if d["fecha_dt"] >= FECHA_ACTUAL_INICIO and d["mes_num"] == 10]
        for d in dias_octubre:
            dias_a_procesar_dict[d["fecha"]] = d
        print("\n" + "=" * 60)
        print("📌 PRIMERA EJECUCIÓN DETECTADA (MODO ACTUAL)")
        print(f"   Objetivo inicial: Todas las sentencias de OCTUBRE {ANO_DEFAULT}")
        print(f"   Días encontrados: {len(dias_a_procesar_dict)} fechas")
        print("=" * 60)
    else:
        ultima_dt = parse_fecha(ultima_fecha_str)
        for d in dias_publicados:
            if d["fecha_dt"] < FECHA_ACTUAL_INICIO:
                continue
            f = d["fecha"]
            if d["fecha_dt"] > ultima_dt:
                dias_a_procesar_dict[f] = d
            elif d["fecha_dt"] == ultima_dt and f in completadas_por_fecha and completadas_por_fecha[f] < d.get("cuantas", 0):
                dias_a_procesar_dict[f] = d

        print("\n" + "=" * 60)
        print("📌 MODO INCREMENTAL ACTUAL (DESDE OCTUBRE 2026)")
        print(f"   Última fecha actual completada: {ultima_fecha_str}")
        if fechas_con_error:
            print(f"   🔄 Días actuales pendientes por reintentar: {', '.join(sorted(fechas_con_error))}")
        print("=" * 60)

    dias_finales = sorted(dias_a_procesar_dict.values(), key=lambda x: x["fecha_dt"])

    if dias_finales:
        print(f"\n📋 Días actuales a procesar en esta ejecución ({len(dias_finales)} fecha(s)):")
        for d in dias_finales:
            extra_info = " (🔄 reintentando pendientes)" if (d["fecha"] in fechas_con_error or (d["fecha"] in completadas_por_fecha and completadas_por_fecha[d["fecha"]] < d.get("cuantas", 0))) else " (🆕 nueva fecha)"
            print(f"   • {d['fecha']} ({d['cuantas']} sentencias){extra_info}")
        return dias_finales, False, False

    print(f"\n✨ ¡Estás al día en sentencias nuevas! No hay publicaciones posteriores al {ultima_fecha_str}.")
    print("   Pasando automáticamente a la revisión histórica de recursos de interpretación (19/01/2000 – 30/09/2026)...")
    dias_hist, hay_mas_hist = determinar_dias_historicos(conn, session)
    return dias_hist, True, hay_mas_hist


# ─── Main ─────────────────────────────────────────────────────────────────────
def _procesar_lote_dias(
    conn,
    session,
    client,
    primary,
    fallback,
    dias_a_procesar,
    modo_historico,
    hay_mas_historico,
    reprocess_all,
    start_time,
):
    """Procesa una lista de días (en modo actual o en modo histórico de recursos de interpretación)."""
    ins_total = 0
    upd_total = 0
    dup_total = 0
    sentencias_total = 0
    dias_completados = 0
    textos_descargados = 0

    clave_control = CLAVE_CONTROL_HIST if modo_historico else CLAVE_CONTROL_ACTUAL
    limite_diario_alcanzado = False
    tiempo_limite_alcanzado = False
    bloqueo_avance_control = False
    _, detalles_pendientes = (
        _obtener_pendientes_descarga_historicos(conn, prefijo_archivo=HIST_BLOQUE_PREFIJO)
        if modo_historico else ({}, {})
    )

    def _contar_errores_dia(fecha_str):
        fecha_sufijo_guion = fecha_str.replace("/", "-")
        c = conn.cursor()
        if modo_historico:
            c.execute(
                "SELECT count(*) FROM estado_bloques "
                "WHERE archivo LIKE ? AND (archivo LIKE ? OR archivo LIKE ?) AND estado = 'ERROR'",
                (f"{HIST_BLOQUE_PREFIJO}%", f"%{fecha_str}%", f"%{fecha_sufijo_guion}%"),
            )
        else:
            c.execute(
                "SELECT count(*) FROM estado_bloques "
                "WHERE archivo NOT LIKE ? AND (archivo LIKE ? OR archivo LIKE ?) AND estado = 'ERROR'",
                (f"{HIST_BLOQUE_PREFIJO}%", f"%{fecha_str}%", f"%{fecha_sufijo_guion}%"),
            )
        return c.fetchone()[0]

    for dia_idx, dia_info in enumerate(dias_a_procesar, 1):
        if limite_diario_alcanzado or tiempo_limite_alcanzado:
            break
        if modo_historico and (time.monotonic() - start_time) / 60.0 >= HIST_MAX_MINUTOS_POR_RUN:
            print(f"\n⏱️  Tope preventivo de tiempo ({HIST_MAX_MINUTOS_POR_RUN} min) alcanzado. Guardando avance histórico...")
            tiempo_limite_alcanzado = True
            break

        fecha_str = dia_info["fecha"]
        solo_archivos = dia_info.get("solo_archivos")
        es_reintento_descarga = solo_archivos is not None
        if es_reintento_descarga:
            modo_etiqueta = "HISTÓRICO · VERIFICACIÓN DESCARGAS"
        elif modo_historico:
            modo_etiqueta = "HISTÓRICO INTERPRETACIÓN"
        else:
            modo_etiqueta = "ACTUAL"

        sentencias, api_ok = listar_sentencias_por_fecha(session, fecha_str, SALA_ID, return_ok=True)

        if modo_historico and not es_reintento_descarga and api_ok and sentencias:
            candidatas = [info for info in sentencias if es_candidata_recurso_interpretacion(info)]
            if not candidatas:
                sentencias_total += len(sentencias)
                errores_restantes = _contar_errores_dia(fecha_str)
                if errores_restantes == 0:
                    tag_ctrl = ""
                    if not bloqueo_avance_control:
                        ultima_guardada = obtener_control(conn, clave_control)
                        ultima_guardada_dt = parse_fecha(ultima_guardada) if ultima_guardada else None
                        fecha_actual_dt = dia_info["fecha_dt"]
                        if not ultima_guardada_dt or fecha_actual_dt > ultima_guardada_dt:
                            guardar_control(conn, clave_control, fecha_str)
                            tag_ctrl = f" · 📌 {fecha_str}"
                    else:
                        tag_ctrl = " · ⏸️ control retenido"
                    dias_completados += 1
                else:
                    bloqueo_avance_control = True
                    tag_ctrl = f" · ⚠️ {errores_restantes} error(es), control retenido"
                print(
                    f"📅 [{dia_idx}/{len(dias_a_procesar)}] {fecha_str} · "
                    f"{len(sentencias)} sentencias (0 candidatas de interpretación){tag_ctrl}"
                )
                continue

        print(f"\n{'━' * 60}")
        print(f"📅 [{dia_idx}/{len(dias_a_procesar)}] ({modo_etiqueta}) PROCESANDO DÍA: {fecha_str}")
        if es_reintento_descarga:
            print(f"   Sentencias diferidas por verificar: {len(solo_archivos)}")
        else:
            print(f"   Decisiones esperadas en portal: {dia_info['cuantas']}")
        print(f"{'━' * 60}")

        if not api_ok:
            print(f"   ⚠ No se pudo consultar la lista de sentencias para {fecha_str}.")
            bloqueo_avance_control = True
            continue
        if not sentencias:
            print(f"   ℹ Sin documentos descargables válidos para {fecha_str}.")
            if not bloqueo_avance_control and not es_reintento_descarga:
                ultima_guardada = obtener_control(conn, clave_control)
                ultima_guardada_dt = parse_fecha(ultima_guardada) if ultima_guardada else None
                if not ultima_guardada_dt or dia_info["fecha_dt"] > ultima_guardada_dt:
                    guardar_control(conn, clave_control, fecha_str)
                    print(f"   📌 Control ({clave_control}) actualizado = {fecha_str}")
            dias_completados += 1
            continue

        print(f"   📥 Sentencias listadas para este día: {len(sentencias)}")

        hubo_errores_graves_en_dia = False
        omitidas_prefiltro = 0

        for idx, info in enumerate(sentencias, 1):
            if limite_diario_alcanzado or tiempo_limite_alcanzado:
                break
            if modo_historico and (time.monotonic() - start_time) / 60.0 >= HIST_MAX_MINUTOS_POR_RUN:
                print(f"\n⏱️  Tope preventivo de tiempo ({HIST_MAX_MINUTOS_POR_RUN} min) alcanzado a mitad del día.")
                tiempo_limite_alcanzado = True
                hubo_errores_graves_en_dia = True
                break

            numero = info["numero"]
            url = info["url"]
            ponente = info["ponente"]
            archivo_id = f"TSJ_Web_SCP_{numero}_{fecha_str.replace('/', '-')}"
            bloque_id = (
                f"{HIST_BLOQUE_PREFIJO}{numero}_{fecha_str.replace('/', '-')}"
                if modo_historico else archivo_id
            )

            if es_reintento_descarga and bloque_id not in solo_archivos:
                continue

            if modo_historico and not es_reintento_descarga and not es_candidata_recurso_interpretacion(info):
                omitidas_prefiltro += 1
                sentencias_total += 1
                continue

            print(f"\n  📖 [{idx}/{len(sentencias)}] Sentencia N° {numero} del {fecha_str}")
            if ponente:
                print(f"     👤 Ponente: {ponente}")
            if info.get("procedimiento"):
                print(f"     📋 Procedimiento: {info['procedimiento']}")

            # 1. Filtro previo por procedimiento: Extradición
            cat_pre, _, _, _ = clasificar_pauta_decision(info)
            if cat_pre == "EXTRADICION":
                print("     🚫 Decisión de Extradición: se omite la extracción según directriz (0 máximas).")
                guardar_estado_bloque(conn, bloque_id, 1, 1, "EXITOSO", 0, "Omitida: Extradición")
                sentencias_total += 1
                continue

            # Descargar texto
            print("     📥 Descargando texto...", end=" ", flush=True)
            texto, status_code = descargar_texto_sentencia(session, url, return_status=True)
            if not texto:
                if modo_historico:
                    if es_reintento_descarga:
                        detalle_prev = detalles_pendientes.get(bloque_id, "")
                        m_int = re.search(r"\[intento (\d+)/(\d+)\]", detalle_prev)
                        intento_actual = (int(m_int.group(1)) if m_int else 0) + 1
                        if status_code in (200, 404, 410) or intento_actual >= 3:
                            motivo = (
                                "HTML vacío (HTTP 200)" if status_code == 200
                                else (f"HTTP {status_code}" if status_code else "error de red")
                            )
                            print(f"⚠ Sigue sin texto tras verificación ({motivo}); se omite definitivamente.", flush=True)
                            guardar_estado_bloque(
                                conn, bloque_id, 1, 1, "EXITOSO", 0,
                                f"Omitida tras reintento: {motivo}",
                            )
                            sentencias_total += 1
                        else:
                            print(f"⚠ Error temporal (HTTP {status_code or 'red'}); queda pendiente (intento {intento_actual}/3).", flush=True)
                            guardar_estado_bloque(
                                conn, bloque_id, 1, 1, "PENDIENTE_DESCARGA", 0,
                                f"Error temporal HTTP {status_code or 'red'} [intento {intento_actual}/3]",
                            )
                    else:
                        if status_code == 404:
                            print("⚠ HTML no disponible (404); diferida para verificar al finalizar histórico.", flush=True)
                            detalle_pend = "HTML 404 pendiente [intento 0/3]"
                        elif status_code == 200:
                            print("⚠ HTML vacío sin texto (HTTP 200); diferida para verificar al finalizar histórico.", flush=True)
                            detalle_pend = "HTML vacío sin texto (HTTP 200) [intento 0/3]"
                        else:
                            print(f"⚠ No se pudo descargar (HTTP {status_code or 'red'}); diferida para verificar al finalizar histórico.", flush=True)
                            detalle_pend = f"Error descarga HTTP {status_code or 'red'} [intento 0/3]"
                        guardar_estado_bloque(conn, bloque_id, 1, 1, "PENDIENTE_DESCARGA", 0, detalle_pend)
                        sentencias_total += 1
                else:
                    if status_code == 404:
                        print("⏳ HTML aún no publicado (404) en TSJ; queda pendiente para reintento.", flush=True)
                        guardar_estado_bloque(
                            conn, bloque_id, 1, 1, "ERROR", 0,
                            "HTML 404 pendiente (esperando publicación en TSJ)",
                        )
                        hubo_errores_graves_en_dia = True
                    else:
                        print("✘ No se pudo descargar", flush=True)
                        hubo_errores_graves_en_dia = True
                continue
            textos_descargados += 1
            print(f"✔ ({len(texto):,} caracteres)", flush=True)

            if not ponente:
                ponente = extraer_ponente_de_texto(texto)
                if ponente:
                    print(f"     👤 Ponente detectado: {ponente}")

            # 2. Clasificar tipo de decisión y pauta de máximas según modo
            if modo_historico:
                categoria, min_m, max_m, instruccion_pauta = clasificar_pauta_historica(info, texto)
                if categoria == "EXTRADICION":
                    print("     🚫 Decisión de Extradición: se omite (0 máximas).")
                    guardar_estado_bloque(conn, bloque_id, 1, 1, "EXITOSO", 0, "Omitida: Extradición")
                    sentencias_total += 1
                    continue
                if categoria == "OMITIDA_NO_INTERPRETACION":
                    print("     ⏭️  No es recurso de interpretación procedente/con lugar: se omite (modo histórico).")
                    guardar_estado_bloque(conn, bloque_id, 1, 1, "EXITOSO", 0, "Omitida: Interpretación no procedente")
                    sentencias_total += 1
                    continue
            else:
                categoria, min_m, max_m, instruccion_pauta = clasificar_pauta_decision(info, texto)
                if categoria == "EXTRADICION":
                    print("     🚫 Decisión de Extradición: se omite la extracción según directriz (0 máximas).")
                    guardar_estado_bloque(conn, bloque_id, 1, 1, "EXITOSO", 0, "Omitida: Extradición")
                    sentencias_total += 1
                    continue

            tipo_decision = determinar_tipo_decision(info, texto)
            print(f"     ⚖️  Tipo de fallo: {categoria} · {tipo_decision} (Pauta: {min_m} a {max_m} máximas)")

            # Aislar el capítulo decisorio previo a la DECISIÓN / DISPOSITIVO
            texto_decisorio, nombre_cap = aislar_capitulo_decisorio(texto)
            print(f"     🎯 Capítulo decisorio: '{nombre_cap}' ({len(texto_decisorio):,} de {len(texto):,} caracteres)", flush=True)

            chunks = chunk_text(texto_decisorio)
            total_chunks = len(chunks)
            pendientes = obtener_bloques_a_procesar(conn, bloque_id, total_chunks, reprocess_all)

            print(f"     📄 Bloques: {total_chunks} total, {len(pendientes)} pendiente(s)", flush=True)

            if not pendientes:
                print("     ✨ Esta sentencia ya estaba procesada exitosamente.")
                sentencias_total += 1
                continue

            maximas_sentencia = []
            bloques_error = []
            for count, c_num in enumerate(pendientes, 1):
                if max_m > 0 and len(maximas_sentencia) >= max_m:
                    print(f"     ⏩ Cuota alcanzada ({len(maximas_sentencia)}/{max_m} máximas). Omitiendo bloque {c_num}.", flush=True)
                    guardar_estado_bloque(conn, bloque_id, c_num, total_chunks, "EXITOSO", 0, "Cuota alcanzada")
                    continue

                chunk = chunks[c_num - 1]
                print(f"     🔄 [{count}/{len(pendientes)}] Analizando bloque {c_num}/{total_chunks}...", end=" ", flush=True)

                cupo_disponible = max_m - len(maximas_sentencia) if max_m > 0 else 0
                try:
                    maximas, ok, err = extract_maximas(
                        client, primary, fallback, chunk, numero, fecha_str, ponente,
                        instruccion_pauta=instruccion_pauta, max_permitidas=cupo_disponible,
                    )
                except LimiteDiarioExcedidoError as e:
                    print(f"\n     🛑 {e}", flush=True)
                    limite_diario_alcanzado = True
                    hubo_errores_graves_en_dia = True
                    guardar_estado_bloque(conn, bloque_id, c_num, total_chunks, "ERROR", 0, str(e))
                    break

                if ok:
                    guardar_estado_bloque(conn, bloque_id, c_num, total_chunks, "EXITOSO", len(maximas))
                    print(f"✔ ({len(maximas)} máximas)", flush=True)
                    if maximas:
                        for m in maximas:
                            m["numero"] = numero
                            m["fecha"] = fecha_str
                        i, u, d = insert_maximas(conn, maximas, archivo_id, modo_historico=modo_historico, enlace=url, tipo_decision=tipo_decision)
                        ins_total += i
                        upd_total += u
                        dup_total += d
                        maximas_sentencia.extend(maximas)
                else:
                    guardar_estado_bloque(conn, bloque_id, c_num, total_chunks, "ERROR", 0, err)
                    bloques_error.append(c_num)
                    print(f"✘ {err[:60]}...", flush=True)

                time.sleep(2)

            if limite_diario_alcanzado or tiempo_limite_alcanzado:
                sentencias_total += 1
                break

            # Pase de recuperación para bloques con error
            if bloques_error and (max_m == 0 or len(maximas_sentencia) < max_m):
                print(f"\n     ⚠️  {len(bloques_error)} bloque(s) con error. Iniciando recuperación...", flush=True)
                time.sleep(6)
                for r in list(bloques_error):
                    if max_m > 0 and len(maximas_sentencia) >= max_m:
                        break
                    print(f"     🔁 Reintentando bloque {r}...", end=" ", flush=True)
                    cupo_disponible = max_m - len(maximas_sentencia) if max_m > 0 else 0
                    try:
                        maximas, ok, err = extract_maximas(
                            client, fallback, primary, chunks[r - 1], numero, fecha_str, ponente,
                            instruccion_pauta=instruccion_pauta, max_permitidas=cupo_disponible,
                            max_retries=5,
                        )
                    except LimiteDiarioExcedidoError as e:
                        print(f"\n     🛑 {e}", flush=True)
                        limite_diario_alcanzado = True
                        hubo_errores_graves_en_dia = True
                        guardar_estado_bloque(conn, bloque_id, r, total_chunks, "ERROR", 0, str(e))
                        break

                    if ok:
                        guardar_estado_bloque(conn, bloque_id, r, total_chunks, "EXITOSO", len(maximas))
                        print(f"✔ RECUPERADO ({len(maximas)} máximas)", flush=True)
                        bloques_error.remove(r)
                        if maximas:
                            for m in maximas:
                                m["numero"] = numero
                                m["fecha"] = fecha_str
                            i, u, d = insert_maximas(conn, maximas, archivo_id, modo_historico=modo_historico, enlace=url, tipo_decision=tipo_decision)
                            ins_total += i
                            upd_total += u
                            dup_total += d
                            maximas_sentencia.extend(maximas)
                    else:
                        guardar_estado_bloque(conn, bloque_id, r, total_chunks, "ERROR", 0, err)
                        print("✘ Fallido.", flush=True)
                        hubo_errores_graves_en_dia = True
                    time.sleep(3)

            sentencias_total += 1

        if omitidas_prefiltro > 0:
            print(f"   ⏭️  {omitidas_prefiltro} sentencia(s) omitida(s) por pre-filtro (no son recursos de interpretación).")

        # Al completar el día, verificar si quedan errores pendientes en este día
        errores_restantes = _contar_errores_dia(fecha_str)

        if errores_restantes == 0 and not hubo_errores_graves_en_dia and not limite_diario_alcanzado and not tiempo_limite_alcanzado:
            if not bloqueo_avance_control:
                ultima_guardada = obtener_control(conn, clave_control)
                ultima_guardada_dt = parse_fecha(ultima_guardada) if ultima_guardada else None
                fecha_actual_dt = dia_info["fecha_dt"]

                if not ultima_guardada_dt or fecha_actual_dt > ultima_guardada_dt:
                    guardar_control(conn, clave_control, fecha_str)
                    print(f"\n  📌 Control ({clave_control}) actualizado: última fecha registrada = {fecha_str}")
            else:
                print(f"\n  ⏸️  Control ({clave_control}) retenido porque un día previo en esta ejecución falló al consultar la API.")
            dias_completados += 1
        else:
            bloqueo_avance_control = True
            print(f"\n  ⚠️  El día {fecha_str} tiene pendientes o se detuvo antes de concluir.")
            print(f"     El control ({clave_control}) NO avanza para retomarlo en la próxima ejecución.")

    pendientes_descarga_restantes, _ = (
        _obtener_pendientes_descarga_historicos(conn, prefijo_archivo=HIST_BLOQUE_PREFIJO)
        if modo_historico else ({}, {})
    )
    if (
        modo_historico
        and not hay_mas_historico
        and not limite_diario_alcanzado
        and not tiempo_limite_alcanzado
        and not bloqueo_avance_control
        and dias_completados == len(dias_a_procesar)
    ):
        if not pendientes_descarga_restantes:
            guardar_control(conn, CLAVE_HIST_COMPLETADO, "1")
            print("\n🏁 Revisión histórica (19/01/2000 – 30/09/2026) marcada como completada.")
        else:
            total_pend = sum(len(v) for v in pendientes_descarga_restantes.values())
            es_lote_verificacion = any(d.get("solo_archivos") is not None for d in dias_a_procesar)
            prefijo = "Verificación de descargas finalizada" if es_lote_verificacion else "Barrido histórico principal completado"
            print(
                f"\n🔄 {prefijo}. Quedan {total_pend} sentencia(s) "
                f"diferida(s) en {len(pendientes_descarga_restantes)} fecha(s) por verificar."
            )

    return {
        "ins": ins_total,
        "upd": upd_total,
        "dup": dup_total,
        "sentencias": sentencias_total,
        "dias_completados": dias_completados,
        "dias_total": len(dias_a_procesar),
        "textos_descargados": textos_descargados,
        "limite_diario": limite_diario_alcanzado,
        "tiempo_limite": tiempo_limite_alcanzado,
        "bloqueo_avance": bloqueo_avance_control,
    }


def main():
    print("=" * 60)
    print("  EXTRACTOR WEB DE JURISPRUDENCIA – SALA DE CASACIÓN PENAL")
    print("  Tribunal Supremo de Justicia de Venezuela")
    print("  Extracción de Máximas Jurídicas Originales")
    print("=" * 60)

    args = sys.argv[1:]
    reprocess_all = "--reprocesar-todo" in args or "--todos" in args
    es_modo_explicito = any(
        a in args for a in ("--fecha", "--mes", "--desde", "--todas", "--todo-el-ano", "--historico")
    )

    conn = init_db()
    session = requests.Session()
    session.verify = False

    # 1) Determinar días a procesar (modo actual o respaldo histórico de recursos de interpretación)
    dias_a_procesar, modo_historico, hay_mas_historico = determinar_dias_a_procesar(conn, session, args)

    if not dias_a_procesar:
        if modo_historico and not hay_mas_historico and obtener_control(conn, CLAVE_HIST_COMPLETADO) != "1":
            pend_hist, _ = _obtener_pendientes_descarga_historicos(conn, prefijo_archivo=HIST_BLOQUE_PREFIJO)
            if not pend_hist:
                guardar_control(conn, CLAVE_HIST_COMPLETADO, "1")
        conn.close()
        return

    # 2) Inicializar cliente multi-proveedor y seleccionar modelos
    print("\n🤖 Inicializando conexión con los proveedores de IA...")
    client = init_client()
    print("\n🔍 Verificando modelos disponibles (primario y respaldo)...")
    primary, fallback = select_model(client)
    print(f"\n✅ Modelo Primario: {primary}")
    print(f"🛡️  Modelo de Respaldo: {fallback}")
    or_backup = client.describe_openrouter_backup()
    if or_backup and not primary.startswith("openrouter:"):
        print(f"🔀 Respaldo OpenRouter: {or_backup}")
    nv_backup = client.describe_nvidia_backup()
    if nv_backup and not primary.startswith("nvidia:"):
        print(f"🟢 Respaldo NVIDIA NIM: {nv_backup}")

    # 3) Procesar día a día
    start_time = time.monotonic()
    total_general_ins = 0
    total_general_upd = 0
    total_general_dup = 0
    total_sentencias_procesadas = 0
    dias_completados_en_run = 0
    dias_totales_en_run = 0
    limite_diario_alcanzado = False
    tiempo_limite_alcanzado = False

    def _acumular(res_lote):
        nonlocal total_general_ins, total_general_upd, total_general_dup
        nonlocal total_sentencias_procesadas, dias_completados_en_run, dias_totales_en_run
        nonlocal limite_diario_alcanzado, tiempo_limite_alcanzado
        total_general_ins += res_lote["ins"]
        total_general_upd += res_lote["upd"]
        total_general_dup += res_lote["dup"]
        total_sentencias_procesadas += res_lote["sentencias"]
        dias_completados_en_run += res_lote["dias_completados"]
        dias_totales_en_run += res_lote["dias_total"]
        limite_diario_alcanzado = res_lote["limite_diario"]
        tiempo_limite_alcanzado = res_lote["tiempo_limite"]

    res = _procesar_lote_dias(
        conn, session, client, primary, fallback,
        dias_a_procesar, modo_historico, hay_mas_historico, reprocess_all, start_time,
    )
    _acumular(res)
    modo_resumen = "HISTÓRICO INTERPRETACIÓN" if modo_historico else "ACTUAL"
    ejecuto_historico = modo_historico
    hay_mas_hist_activo = hay_mas_historico if modo_historico else False
    bloqueo_hist = res["bloqueo_avance"] if modo_historico else False

    # Si en modo automático actual todas las sentencias nuevas devolvieron 404 (aún sin HTML),
    # quedan marcadas como pendientes y aprovechamos la cuota de hoy en el modo histórico.
    if (
        not modo_historico
        and not es_modo_explicito
        and res["textos_descargados"] == 0
        and not limite_diario_alcanzado
    ):
        print("\n⏳ Las sentencias actuales aún no tienen HTML disponible en el TSJ; quedan pendientes para la próxima corrida.")
        print("   Pasando al modo histórico de recursos de interpretación (19/01/2000 – 30/09/2026) para aprovechar la ejecución...")
        dias_hist, hay_mas_hist = determinar_dias_historicos(conn, session)
        if dias_hist:
            res_hist = _procesar_lote_dias(
                conn, session, client, primary, fallback,
                dias_hist, True, hay_mas_hist, reprocess_all, start_time,
            )
            _acumular(res_hist)
            modo_resumen = "ACTUAL + HISTÓRICO INTERPRETACIÓN"
            ejecuto_historico = True
            hay_mas_hist_activo = hay_mas_hist
            bloqueo_hist = res_hist["bloqueo_avance"]
        elif not hay_mas_hist and obtener_control(conn, CLAVE_HIST_COMPLETADO) != "1":
            pend_hist, _ = _obtener_pendientes_descarga_historicos(conn, prefijo_archivo=HIST_BLOQUE_PREFIJO)
            if not pend_hist:
                guardar_control(conn, CLAVE_HIST_COMPLETADO, "1")

    # Si el barrido histórico principal concluyó en esta corrida y quedan descargas diferidas,
    # iniciar de inmediato la fase de verificación post-histórico si aún hay tiempo y cuota.
    if (
        ejecuto_historico
        and not hay_mas_hist_activo
        and not limite_diario_alcanzado
        and not tiempo_limite_alcanzado
        and not bloqueo_hist
        and obtener_control(conn, CLAVE_HIST_COMPLETADO) != "1"
    ):
        pend_verif, _ = _obtener_pendientes_descarga_historicos(conn, prefijo_archivo=HIST_BLOQUE_PREFIJO)
        if pend_verif:
            dias_verif, hay_mas_verif = determinar_dias_historicos(conn, session)
            if dias_verif and all(d.get("solo_archivos") is not None for d in dias_verif):
                res_verif = _procesar_lote_dias(
                    conn, session, client, primary, fallback,
                    dias_verif, True, hay_mas_verif, reprocess_all, start_time,
                )
                _acumular(res_verif)

    if limite_diario_alcanzado:
        print("\n" + "=" * 60)
        print("🛑 LÍMITE DE CUOTA ALCANZADO EN LOS PROVEEDORES CONFIGURADOS")
        print("   Se agotó la cuota disponible en Gemini, OpenRouter y/o NVIDIA NIM por el día de hoy.")
        print("   Todas las máximas y sentencias procesadas con éxito están aseguradas en la BD.")
        print("   Las sentencias restantes quedaron registradas y se retomarán automáticamente")
        print("   en la próxima ejecución programada (a las 8:15 PM).")
        print("=" * 60)
        conn.commit()
    elif tiempo_limite_alcanzado:
        print("\n" + "=" * 60)
        print("⏱️  CIERRE PREVENTIVO POR TIEMPO DE EJECUCIÓN")
        print("   Todo el progreso histórico completado hasta aquí quedó guardado.")
        print("   Se continuará automáticamente desde la siguiente fecha en la próxima ejecución.")
        print("=" * 60)
        conn.commit()

    # 4) Resumen final
    total_ext, sent_unicas = count_sentencias(conn)
    print(f"\n{'=' * 60}")
    print(f"  RESUMEN DE EJECUCIÓN WEB ({modo_resumen})")
    print(f"{'=' * 60}")
    print(f"  📅 Días procesados:            {dias_completados_en_run}/{dias_totales_en_run}")
    print(f"  📄 Sentencias analizadas:      {total_sentencias_procesadas}")
    print(f"  ✅ Máximas nuevas añadidas:    {total_general_ins}")
    print(f"  📝 Máximas enriquecidas:       {total_general_upd}")
    print(f"  🔄 Duplicadas sin cambios:     {total_general_dup}")
    print(f"  📋 Total extractos en BD:      {total_ext}")
    print(f"  ⚖️  Sentencias únicas en BD:    {sent_unicas}")
    print(f"  🗄  Base de datos:              {DB_PATH}")
    client.print_usage_summary()

    # 5) Exportar CSV
    export_csv(conn)
    conn.close()
    print(f"\n✅ Proceso finalizado.")


if __name__ == "__main__":
    main()
