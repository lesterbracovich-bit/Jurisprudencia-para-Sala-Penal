# Sistema Automatizado de Extracción y Consulta de Jurisprudencia del TSJ

**Español** | [Read in English](README.en.md)

**Plataforma LegalTech de extremo a extremo para ingesta web automatizada, extracción de máximas jurídicas con IA multi-proveedor, almacenamiento estructurado en SQLite y consulta interactiva en la nube.**

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Streamlit](https://img.shields.io/badge/Streamlit-Visor_Web-FF4B4B?style=for-the-badge&logo=streamlit&logoColor=white)](https://streamlit.io/)
[![SQLite](https://img.shields.io/badge/SQLite-Base_de_Datos-003B57?style=for-the-badge&logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![GitHub Actions](https://img.shields.io/badge/GitHub_Actions-Automatizaci%C3%B3n_CI%2FCD-2088FF?style=for-the-badge&logo=githubactions&logoColor=white)](https://github.com/features/actions)
[![Google Gemini](https://img.shields.io/badge/Google_Gemini-google--genai-4285F4?style=for-the-badge&logo=googlegemini&logoColor=white)](https://ai.google.dev/)
[![OpenRouter](https://img.shields.io/badge/OpenRouter-Respaldo_LLM-6366F1?style=for-the-badge)](https://openrouter.ai/)
[![NVIDIA NIM](https://img.shields.io/badge/NVIDIA_NIM-Respaldo_LLM-76B900?style=for-the-badge&logo=nvidia&logoColor=white)](https://build.nvidia.com/)
[![Playwright](https://img.shields.io/badge/Playwright-Keep_Awake-2EAD33?style=for-the-badge&logo=playwright&logoColor=white)](https://playwright.dev/)

## Demo en vivo

> **Aplicación desplegada en Streamlit Cloud:**
> [Abrir Visor Web de Jurisprudencia TSJ](https://jurisprudencia-para-sala-penal-gnwdevxuyzgv89a6yidpq5.streamlit.app/)

La aplicación en línea consulta directamente la base de datos actualizada en este repositorio y se mantiene activa de forma automatizada cada 6 horas mediante un flujo programado con Playwright en GitHub Actions.

---

## Problema que resuelve y propuesta de valor

### El desafío operativo

En la práctica jurídica y en los proyectos de análisis legal a gran escala, la jurisprudencia del Tribunal Supremo de Justicia (TSJ) de Venezuela se publica diariamente como documentos HTML extensos y no estructurados a través de su portal institucional. Para abogados litigantes, investigadores y equipos judiciales, localizar criterios vinculantes actuales, distinguir la doctrina propia de la Sala frente a alegatos de las partes y rastrear líneas de ratificación de precedentes implica horas de revisión manual y un alto riesgo de omisión.

### Propuesta de valor

Este proyecto implementa un pipeline completo de ingeniería de datos e inteligencia artificial aplicada al dominio jurídico (LegalTech), diseñado bajo principios de confiabilidad operativa, trazabilidad y bajo costo de infraestructura:

- **Automatización diaria desatendida:** consulta el calendario oficial del TSJ a través de su API JSON (Liferay), descarga nuevas sentencias de la Sala de Casación Penal, extrae criterios doctrinales estructurados y publica los cambios automáticamente en GitHub y en el visor web.
- **Precisión jurídica sobre documentos extensos:** antes de invocar modelos de lenguaje, un módulo determinístico aísla el capítulo decisorio previo al fallo, excluyendo antecedentes fácticos, transcripciones de denuncias y partes dispositivas. Esto reduce el ruido contextual y optimiza el consumo de tokens.
- **Alta disponibilidad en inferencia IA a costo controlado:** el orquestador multi-proveedor conmuta automáticamente entre Google Gemini, OpenRouter y NVIDIA NIM ante límites diarios (HTTP 429), saturación temporal (HTTP 500/503) o respuestas lentas, garantizando continuidad operativa con múltiples claves y modelos de respaldo.
- **Calidad de datos y enriquecimiento sin gasto adicional de IA:** incorpora deduplicación semántica, encadenamiento automático de ratificaciones, verificación HTTP de enlaces oficiales del TSJ, clasificación determinística en 10 tipos de decisión y herramientas de auditoría y fusión segura de bases de datos.
- **Entrega inmediata para usuarios finales:** los resultados quedan disponibles simultáneamente en una interfaz web intuitiva (Streamlit), en archivo CSV compatible con Excel y, opcionalmente, sincronizados en Google Drive mediante webhook de Google Apps Script.

---

## Arquitectura del sistema

El flujo integral abarca desde la obtención de sentencias oficiales y documentos locales hasta la publicación continua en SQLite, CSV, Google Drive y Streamlit Cloud:

```mermaid
flowchart TD
    subgraph Fuentes["1. Fuentes de datos"]
        TSJ_API["Portal TSJ: API JSON Liferay (www.tsj.gob.ve)"]
        TSJ_HTML["Archivo oficial HTML (historico.tsj.gob.ve)"]
        DOCS["Documentos locales PDF y DOCX (Documentos_Jurisprudencia)"]
    end

    subgraph Orquestacion["2. Orquestación y extracción (GitHub Actions + Python)"]
        GHA_DAILY["Workflow extractor_diario.yml (Cron diario 21:00 UTC / self-hosted)"]
        GHA_MANUAL["Workflows bajo demanda (art452, enlazador, clasificador)"]
        EXT_WEB["extractor_web.py: aislamiento del capítulo decisorio y chunking"]
        EXT_DOC["extractor.py: lectura PDF (pdfplumber) y DOCX (python-docx)"]
        EXT_452["extractor_art452.py: búsqueda focalizada Art. 452 COPP"]
    end

    subgraph IA["3. Orquestador IA multi-proveedor (llm_client.py)"]
        ROUTER["MultiProviderClient: rotación multi-clave, cooldown y parser JSON"]
        GEMINI["Google Gemini (google-genai)"]
        OPENROUTER["OpenRouter (REST OpenAI-compatible)"]
        NVIDIA["NVIDIA NIM (REST + SSE streaming)"]
    end

    subgraph Calidad["4. Enriquecimiento, auditoría y consolidación"]
        LINK["enlazador_tsj.py: verificación HTTP de enlaces oficiales"]
        CLF["clasificador_decisiones.py: 10 categorías (ThreadPoolExecutor)"]
        AUD["auditor_gemini35.py: auditoría jurídica con modelos superiores"]
        MERGE["fusionar_y_publicar.py: fusión segura auditada + GitHub + local"]
    end

    subgraph Datos["5. Almacenamiento y distribución"]
        SQLITE["SQLite (jurisprudencia_ia.db): 4 tablas operativas"]
        CSV["Exportación Excel (reporte_jurisprudencia.csv)"]
        DRIVE["Google Drive vía webhook Apps Script (drive_sync.py)"]
        REPO["Repositorio GitHub (rama main)"]
    end

    subgraph Consumo["6. Visualización y disponibilidad"]
        STREAMLIT["Aplicación Streamlit (visor_web.py) en Streamlit Cloud"]
        KEEP["Workflow keep_awake.yml (Playwright cada 6h en ubuntu-latest)"]
    end

    GHA_DAILY --> EXT_WEB
    GHA_MANUAL --> EXT_452
    GHA_MANUAL --> LINK
    GHA_MANUAL --> CLF

    TSJ_API --> EXT_WEB
    TSJ_HTML --> EXT_WEB
    TSJ_API --> EXT_452
    TSJ_HTML --> EXT_452
    DOCS --> EXT_DOC

    EXT_WEB --> ROUTER
    EXT_DOC --> ROUTER
    EXT_452 --> ROUTER
    AUD --> ROUTER

    ROUTER --> GEMINI
    ROUTER --> OPENROUTER
    ROUTER --> NVIDIA

    EXT_WEB --> SQLITE
    EXT_DOC --> SQLITE
    EXT_452 --> SQLITE
    TSJ_API --> LINK
    TSJ_HTML --> LINK
    LINK --> SQLITE
    TSJ_API --> CLF
    CLF --> SQLITE
    SQLITE --> AUD
    AUD --> MERGE
    MERGE --> SQLITE

    SQLITE --> CSV
    CSV --> DRIVE
    SQLITE --> REPO
    CSV --> REPO

    REPO --> STREAMLIT
    SQLITE --> STREAMLIT
    KEEP --> STREAMLIT
```

### Estructura y volumen de la base de datos SQLite (`jurisprudencia_ia.db`)

La base de datos local (aproximadamente 6,1 MB en su corte de diciembre de 2026) está diseñada para soportar ejecución incremental, recuperación ante fallos y trazabilidad completa sin depender de servidores externos:

| Tabla | Registros (corte dic. 2026) | Propósito técnico |
| :--- | :---: | :--- |
| `sentencias` | 1.725 extractos (1.628 sentencias únicas) | Almacena cada máxima doctrinal con `numero`, `sala`, `fecha`, `tema`, `extracto`, `contenido_citado`, `ratificaciones`, `archivo_origen`, `enlace`, `enlace_estado` y `tipo_decision`, respaldada por el índice `idx_sentencias_num_sala(numero, sala)`. |
| `estado_bloques` | 17.821 bloques | Control granular de fragmentos procesados por documento o sentencia (`archivo`, `bloque_idx`, `total_bloques`, `estado`, `sentencias_detectadas`, `error_detalle`), permitiendo pausar y reanudar sin reprocesar bloques exitosos. |
| `control_web` | 6 claves de control | Persiste cursores cronológicos independientes para el barrido diario actual, el barrido histórico de recursos de interpretación y banderas de auditoría completada. |
| `auditoria_gemini35` | 277 sentencias | Registro de control de calidad sobre sentencias procesadas previamente con modelos livianos (`MANTENIDA`: 80, `INSERTADA`: 100, `CONFIRMADA_VACIA`: 59, `CORREGIDA`: 37, `ELIMINADA`: 1). |

**Cobertura verificada del acervo actual en `sentencias`:**

- **Rango cronológico:** sentencias fechadas desde el 19/01/2000 hasta el 04/12/2026 (último cursor diario ejecutado: 14/12/2026).
- **Trazabilidad documental:** 1.719 extractos cuentan con enlace oficial verificado hacia `historico.tsj.gob.ve` (99,6%) y 293 incluyen líneas explícitas de ratificación de precedentes.
- **Distribución por Sala:** Sala de Casación Penal (1.703), Sala Constitucional (21) y Sala Plena (1).
- **Distribución por tipo de decisión:** Nulidad / Nulidad de oficio (1.174), Con Lugar (212), Manifiestamente infundado / Desestimado (158), Inadmisible (45), Avocamiento (42), Otros / Doctrina general (24), Sin Lugar (23), Recurso de Interpretación (22), Conflicto de Competencia (17) y Radicación (8).

---

## Características técnicas clave

### 1. Web scraping estructurado y procesamiento documental (ETL)
- **Consumo directo de la API Liferay del TSJ:** consulta los endpoints `listDayByAnoSala` y `listDecisionByFechaSala` con `requests` y limpia el HTML oficial con `BeautifulSoup4` priorizando el contenedor `WordSection1`.
- **Aislamiento del capítulo decisorio:** mediante expresiones regulares especializadas (`aislar_capitulo_decisorio` en `extractor_web.py`), localiza la sección de motivación de fondo inmediatamente anterior a la parte dispositiva, omitiendo antecedentes y alegatos de las partes.
- **Chunking con solapamiento y control de pautas:** divide textos largos en bloques de 25.000 caracteres con 3.000 caracteres de solapamiento, aplica cuotas dinámicas de extracción según la categoría del fallo (excluyendo extradiciones y priorizando nulidades o fallos con lugar) y mantiene cursores separados para novedades diarias y barrido histórico de recursos de interpretación (2000-2026).
- **Ingesta de compendios locales (`extractor.py`):** procesa documentos `.pdf` con `pdfplumber` y `.docx` (párrafos y tablas) con `python-docx` bajo el mismo esquema relacional y recuperación de bloques fallidos.

### 2. Orquestador IA multi-proveedor tolerante a fallos (`llm_client.py`)
- **Arquitectura en tres capas con conmutación automática:** soporta múltiples claves API por proveedor (`GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `NVIDIA_API_KEY` y variantes `_2` a `_4`) y orden configurable mediante `PROVIDER_ORDER`.
- **Modelos configurados en el código real:**
  - **Google Gemini (`google-genai`):** `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.7-flash` y `gemini-3.6-flash` (más `gemini-4-argon` y `gemini-4-neon` en `extractor_art452.py`, y `gemini-3.5-flash-lite` en `extractor.py`).
  - **OpenRouter (capa gratuita con esfuerzo de razonamiento configurable):** `nvidia/nemotron-3-ultra-550b-a55b:free`, `nvidia/nemotron-3.5-super-vl:free`, `google/gemma-4-31b-it:free`, `baidu/ernie-5.5-flash-preview:free`, `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free`, `google/gemma-4-26b-a4b-it:free`, `nvidia/nemotron-3.5-lightning:free` y `openrouter/free`.
  - **NVIDIA NIM (con soporte de streaming SSE y validación contra `/v1/models`):** `mistralai/mistral-large-4-1t-a52b`, `moonshotai/kimi-k3.1-pro`, `nvidia/nemotron-3-ultra-550b-a55b`, `nvidia/nemotron-3.5-super-vl-120b-a12b`, `z-ai/glm-5.3-flash`, `minimaxai/minimax-m3.1-flash`, `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`, `nvidia/nemotron-3.5-lightning-30b-a3b` y `google/gemma-3-12b-it`.
- **Resiliencia operativa:** clasifica errores (`auth_or_payment`, `daily_limit`, `model_unavailable`, `busy`), aplica enfriamiento progresivo (*cooldown*) por modelo y por proveedor ante lentitud o saturación, y extrae listas JSON limpiando bloques `<think>` y delimitadores Markdown.

### 3. Deduplicación semántica, enriquecimiento determinístico y auditoría
- **Control anti-duplicados e historial de precedentes:** compara extractos normalizados mediante `difflib.SequenceMatcher`, similitud Jaccard y n-gramas (*shingles* de 5 palabras en `extractor_art452.py`). Cuando una sentencia nueva reitera una máxima existente, actualiza el campo `ratificaciones` del precedente original sin duplicar filas.
- **Enlazador oficial sin consumo de IA (`enlazador_tsj.py`):** consulta las 7 salas del TSJ, valida respuestas HTTP en `historico.tsj.gob.ve` y opera de forma idempotente omitiendo registros ya resueltos.
- **Clasificador concurrente de decisiones (`clasificador_decisiones.py`):** etiqueta registros en 10 categorías canónicas combinando consultas paralelas (`ThreadPoolExecutor` con 8 hilos) a la API TSJ y respaldo basado en reglas textuales.
- **Auditoría y fusión segura (`auditor_gemini35.py` y `fusionar_y_publicar.py`):** permite reevaluar extractos generados por modelos livianos y fusionar de forma atómica la base auditada, la versión de GitHub `main` y la base local preservando metadatos y decisiones de auditoría.

### 4. Automatización CI/CD y sincronización multicanal
- **5 flujos de GitHub Actions:** extracción diaria programada (`0 21 * * *`, equivalente a las 5:00 PM hora de Venezuela), extracción especializada de 6 objetivos del artículo 452 COPP, enlazado oficial, clasificación de tipos de decisión y reactivación automática de Streamlit Cloud cada 6 horas (`keep_awake.yml` con Playwright y Chromium).
- **Exportación e integración con la nube:** genera `reporte_jurisprudencia.csv` en formato UTF-8 con BOM y delimitador `;` (listo para Excel en español) y admite sincronización automática hacia Google Drive vía webhook HTTPS de Google Apps Script (`drive_sync.py`).

### 5. Aplicación web interactiva en Streamlit (`visor_web.py`)
- **Búsqueda y filtrado instantáneo:** búsqueda sobre tema, criterio jurídico, cita textual, ratificaciones y número de sentencia; filtros combinables por Sala y por Tipo de Decisión mediante barra lateral y botones rápidos (`st.pills`) con contadores dinámicos.
- **Experiencia orientada al usuario jurídico:** interfaz adaptable a modo claro y oscuro, ordenamiento cronológico ascendente o descendente, paginación configurable (20, 50, 100 o todos los registros), estadísticas agregadas y descarga en CSV de la vista filtrada.
- **Productividad en redacción legal:** botones integrados con JavaScript para copiar al portapapeles en un clic la cita textual formateada, los datos formales de la sentencia o ambos elementos combinados, junto al enlace directo a la sentencia oficial en el portal del TSJ.

---

## Estructura del repositorio

```text
Jurisprudencia-para-Sala-Penal/
├── .github/
│   └── workflows/
│       ├── extractor_diario.yml         # Pipeline diario programado (21:00 UTC, self-hosted)
│       ├── extractor_art452.yml         # Ejecución manual de máximas Art. 452 COPP (self-hosted)
│       ├── enlazador_tsj.yml            # Enlazado masivo de URLs oficiales TSJ (sin IA)
│       ├── clasificador_decisiones.yml  # Clasificación masiva por tipo de fallo (sin IA)
│       └── keep_awake.yml               # Monitor Playwright cada 6h para Streamlit Cloud
├── assets/                              # Capturas de pantalla reales del visor web (PNG)
├── visor_web.py                         # Aplicación web interactiva en Streamlit
├── extractor_web.py                     # Scraper API/HTML del TSJ y extractor de máximas con IA
├── extractor.py                         # Extractor local de sentencias desde archivos PDF y DOCX
├── extractor_art452.py                  # Extractor especializado sobre motivos de casación (Art. 452 COPP)
├── llm_client.py                        # Cliente multi-proveedor IA (Gemini, OpenRouter, NVIDIA NIM)
├── enlazador_tsj.py                     # Verificador y enlazador de URLs oficiales del TSJ
├── clasificador_decisiones.py           # Clasificador determinístico y concurrente de tipos de fallo
├── auditor_gemini35.py                  # Auditor de calidad de extractos con modelos de mayor capacidad
├── fusionar_y_publicar.py               # Fusionador atómico de bases SQLite y publicación a GitHub
├── drive_sync.py                        # Sincronización del CSV hacia Google Drive vía Apps Script
├── jurisprudencia_ia.db                 # Base de datos SQLite con extractos y tablas de control
├── reporte_jurisprudencia.csv           # Exportación tabular compatible con Excel (UTF-8 BOM, ';')
├── requirements.txt                     # Dependencias base del pipeline de extracción web
├── iniciar_visor.bat                    # Lanzador local en Windows para el visor Streamlit
├── iniciar_auditor_35.bat               # Lanzador local en Windows para la auditoría de extractos
├── README.md                            # Documentación técnica y presentación de portafolio (español)
└── README.en.md                         # Documentación técnica y presentación de portafolio (inglés)
```

---

## Instalación y uso local

### Requisitos previos

- Python 3.11 o superior.
- Git (para clonar el repositorio y utilizar funciones de sincronización).
- Al menos una clave API de Google AI Studio (Gemini), OpenRouter o NVIDIA NIM si se desean ejecutar los módulos de extracción o auditoría con IA. El visor web, el enlazador de URLs y el clasificador funcionan sin claves API de IA.

### 1. Clonar el repositorio e instalar dependencias

```bash
git clone https://github.com/lesterbracovich-bit/Jurisprudencia-para-Sala-Penal.git
cd Jurisprudencia-para-Sala-Penal
```

Crear y activar un entorno virtual:

```powershell
# Windows (PowerShell)
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

```bash
# Linux / macOS
python3 -m venv .venv
source .venv/bin/activate
```

Instalar dependencias según los módulos a utilizar:

```bash
# Dependencias base del pipeline de extracción web (incluidas en requirements.txt)
pip install -r requirements.txt

# Dependencias adicionales para ejecutar el visor web localmente (visor_web.py)
pip install streamlit pandas

# Dependencias adicionales para procesar archivos locales PDF y DOCX (extractor.py)
pip install pdfplumber python-docx
```

### 2. Configurar variables de entorno (opcional para extracción y sincronización)

Definir las variables en la sesión actual, en GitHub Actions Secrets o en un archivo `.env` local (nunca versionar claves reales en el repositorio):

| Variable | Requerida para | Descripción |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` (y `_2` a `_4`) | Extracción IA / Auditoría | Clave(s) de Google AI Studio para `google-genai`. |
| `OPENROUTER_API_KEY` (y `_2` a `_4`) | Respaldo IA (capa 2) | Clave(s) de OpenRouter para modelos gratuitos de respaldo. |
| `NVIDIA_API_KEY` (y `_2` a `_4`) | Respaldo IA (capa 3) | Clave(s) de NVIDIA NIM (`build.nvidia.com`). |
| `PROVIDER_ORDER` | Opcional | Orden de prioridad de proveedores (por defecto `gemini,openrouter,nvidia`). |
| `DRIVE_WEBHOOK_URL` | Opcional (`drive_sync.py`) | URL de despliegue Web App (`/exec`) de Google Apps Script. |
| `DRIVE_WEBHOOK_TOKEN` | Opcional (`drive_sync.py`) | Token secreto validado por el webhook de Google Apps Script. |
| `DRIVE_FILENAME` | Opcional (`drive_sync.py`) | Nombre de archivo destino en Google Drive. |

### 3. Comandos de ejecución

**Iniciar el visor web interactivo (Streamlit):**

```bash
python -m streamlit run visor_web.py
```

En Windows también puede iniciarse mediante `iniciar_visor.bat`.

**Ejecutar la extracción automatizada desde el portal del TSJ:**

```bash
# Modo incremental automático (procesa fechas nuevas y continúa histórico si está al día)
python extractor_web.py

# Ejemplos de ejecución controlada por parámetros
python extractor_web.py --fecha 23/10/2026
python extractor_web.py --mes 10
python extractor_web.py --desde 01/10/2026
python extractor_web.py --historico
```

**Ejecutar utilidades complementarias:**

```bash
# Extraer sentencias desde archivos PDF y DOCX en Documentos_Jurisprudencia/
python extractor.py

# Enlazar URLs oficiales verificadas del TSJ (sin API keys de IA)
python enlazador_tsj.py

# Clasificar tipos de decisión mediante API TSJ y respaldo heurístico (sin API keys de IA)
python clasificador_decisiones.py

# Extraer máximas especializadas del Art. 452 COPP (soporta --solo-escaneo y --reprocesar)
python extractor_art452.py

# Auditar extractos previos y fusionar resultados en jurisprudencia_ia.db
python auditor_gemini35.py
python fusionar_y_publicar.py
```

---

## Capturas de pantalla

### Vista general del visor jurídico y buscador en tiempo real
![Vista general del visor de jurisprudencia TSJ](assets/visor_principal.png)

### Panel lateral de filtros, distribución por Sala y métricas del acervo
![Panel lateral de filtros y estadísticas del visor](assets/filtros_estadisticas.png)

### 1. Criterio de nulidad (tarjeta con cita textual, ratificaciones y copiado en un clic)
**Sentencia N° 465 (02/10/2026) | Sala de Casación Penal | Tipo de fallo: Nulidad / Nulidad de oficio**

Ejemplo de nulidad absoluta por vicio de inmotivación y falta de determinación precisa y circunstanciada de los hechos, mostrando la trazabilidad de precedentes (`Ratifica a` y `Ratificada por`), la cita literal, los botones de copiado rápido y el enlace oficial verificado al portal del TSJ.

![Criterio de nulidad: Sentencia N° 465 del 02/10/2026](assets/criterio_nulidad.png)

### 2. Recurso de casación declarado Con Lugar
**Sentencia N° 513 (10/12/2004) | Sala de Casación Penal | Tipo de fallo: Con Lugar**

Ejemplo de recurso de casación declarado con lugar por inobservancia de los artículos 331, 437 y 447 numeral 2 del COPP, ratificando la inapelabilidad del auto de apertura a juicio y ordenando la reposición de la causa.

![Recurso de casación declarado Con Lugar: Sentencia N° 513 del 10/12/2004](assets/criterio_casacion_con_lugar.png)

### 3. Criterio novedoso: fraude procesal por simulación de continuidad
**Sentencia N° 668 (24/11/2026) | Sala de Casación Penal | Tipo de fallo: Nulidad / Nulidad de oficio**

Criterio reciente donde la Sala califica expresamente como fraude procesal la realización de audiencias vacías bajo el rótulo de "incidencias" para simular continuidad (art. 319 COPP) y evadir la declaratoria de interrupción del juicio oral tras diez días de suspensión (art. 320 COPP).

![Criterio novedoso sobre fraude procesal: Sentencia N° 668 del 24/11/2026](assets/criterio_novedoso_fraude_procesal.png)

### 4. Criterio novedoso: límite constitucional y convencional de la amnistía
**Sentencia N° 636 (16/11/2026) | Sala de Casación Penal | Tipo de fallo: Sin Lugar**

Criterio reciente que aplica control de convencionalidad y el bloque de constitucionalidad (artículo 23 constitucional y Convención de Belém do Pará) para fijar la violencia contra la mujer como límite infranqueable para la concesión de amnistías.

![Criterio novedoso sobre límite convencional de la amnistía: Sentencia N° 636 del 16/11/2026](assets/criterio_novedoso_amnistia.png)

### Flujos automatizados en GitHub Actions
![Flujos automatizados en GitHub Actions](assets/acciones_github.png)
