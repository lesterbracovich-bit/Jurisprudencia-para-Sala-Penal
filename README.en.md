# Automated Jurisprudence Extraction and Search System (TSJ Venezuela)

[Leer en Español](README.md) | **English**

**End-to-end LegalTech platform for automated web scraping, multi-provider AI extraction of legal maxims, structured SQLite storage, and cloud-hosted interactive search.**

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Streamlit](https://img.shields.io/badge/Streamlit-Web_Viewer-FF4B4B?style=for-the-badge&logo=streamlit&logoColor=white)](https://streamlit.io/)
[![SQLite](https://img.shields.io/badge/SQLite-Database-003B57?style=for-the-badge&logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![GitHub Actions](https://img.shields.io/badge/GitHub_Actions-CI%2FCD_Automation-2088FF?style=for-the-badge&logo=githubactions&logoColor=white)](https://github.com/features/actions)
[![Google Gemini](https://img.shields.io/badge/Google_Gemini-google--genai-4285F4?style=for-the-badge&logo=googlegemini&logoColor=white)](https://ai.google.dev/)
[![OpenRouter](https://img.shields.io/badge/OpenRouter-LLM_Fallback-6366F1?style=for-the-badge)](https://openrouter.ai/)
[![NVIDIA NIM](https://img.shields.io/badge/NVIDIA_NIM-LLM_Fallback-76B900?style=for-the-badge&logo=nvidia&logoColor=white)](https://build.nvidia.com/)
[![Playwright](https://img.shields.io/badge/Playwright-Keep_Awake-2EAD33?style=for-the-badge&logo=playwright&logoColor=white)](https://playwright.dev/)

## Live Demo

> **Deployed on Streamlit Cloud:**
> [Launch TSJ Jurisprudence Web Viewer](https://jurisprudencia-para-sala-penal-gnwdevxuyzgv89a6yidpq5.streamlit.app/)

The live web application reads directly from the up-to-date SQLite database stored in this repository and is kept awake automatically every 6 hours via a scheduled Playwright workflow in GitHub Actions.

---

## Problem Statement and Value Proposition

### The Operational Challenge

In legal practice and large-scale legal research, rulings from Venezuela's Supreme Tribunal of Justice (TSJ) are published daily as long, unstructured HTML documents through an institutional Liferay portal. For litigators, legal researchers, and judicial teams, locating binding doctrine, separating the court's own reasoning (*ratio decidendi*) from party pleadings, and tracking precedent ratification chains requires hours of manual review and carries a high risk of missed criteria.

### Value Proposition

This project delivers a production-grade LegalTech data engineering and applied AI pipeline engineered for reliability, traceability, and minimal infrastructure cost:

- **Unattended daily automation:** queries the official TSJ Liferay JSON API, downloads newly published Criminal Cassation Chamber rulings, extracts structured doctrinal maxims, and commits updates automatically to GitHub and the live web app.
- **High doctrinal precision on long legal texts:** prior to LLM inference, a deterministic parser isolates the decisive reasoning chapter immediately preceding the final disposition, filtering out procedural background, party allegations, and boilerplate. This improves extraction accuracy while substantially reducing token usage.
- **Resilient multi-provider AI inference at controlled cost:** a custom multi-provider orchestrator switches automatically across Google Gemini, OpenRouter, and NVIDIA NIM when hitting daily quotas (HTTP 429), transient server overload (HTTP 500/503), or slow latency, supporting multiple API keys and fallback models per provider.
- **Zero-LLM-cost enrichment and data quality controls:** combines semantic deduplication, automatic precedent ratification chaining, HTTP verification of official TSJ source URLs, deterministic classification into 10 canonical ruling categories, quality auditing, and atomic multi-source SQLite merging.
- **Ready-to-use delivery for end users:** curated jurisprudence is simultaneously accessible via an interactive Streamlit web interface, an Excel-ready CSV export, and optional automated synchronization to Google Drive via a Google Apps Script webhook.

---

## System Architecture

The end-to-end architecture covers ingestion from official court endpoints and local files through multi-provider AI extraction, deterministic enrichment, versioned storage, and cloud delivery:

```mermaid
flowchart TD
    subgraph Sources["1. Data Sources"]
        TSJ_API["TSJ Portal: Liferay JSON API (www.tsj.gob.ve)"]
        TSJ_HTML["Official HTML Archive (historico.tsj.gob.ve)"]
        DOCS["Local PDF and DOCX Files (Documentos_Jurisprudencia)"]
    end

    subgraph Orchestration["2. Orchestration and Extraction (GitHub Actions + Python)"]
        GHA_DAILY["Workflow extractor_diario.yml (Daily cron 21:00 UTC / self-hosted)"]
        GHA_MANUAL["On-demand Workflows (art452, enlazador, clasificador)"]
        EXT_WEB["extractor_web.py: decisive chapter isolation and chunking"]
        EXT_DOC["extractor.py: PDF (pdfplumber) and DOCX (python-docx) parsing"]
        EXT_452["extractor_art452.py: targeted Art. 452 COPP doctrine extractor"]
    end

    subgraph AI["3. Multi-Provider AI Orchestrator (llm_client.py)"]
        ROUTER["MultiProviderClient: multi-key failover, cooldowns, JSON parser"]
        GEMINI["Google Gemini (google-genai)"]
        OPENROUTER["OpenRouter (OpenAI-compatible REST)"]
        NVIDIA["NVIDIA NIM (REST + SSE streaming)"]
    end

    subgraph Quality["4. Enrichment, Auditing, and Consolidation"]
        LINK["enlazador_tsj.py: official URL HTTP verification"]
        CLF["clasificador_decisiones.py: 10 categories (ThreadPoolExecutor)"]
        AUD["auditor_gemini35.py: legal quality audit with higher-tier models"]
        MERGE["fusionar_y_publicar.py: atomic merge of audited + GitHub + local DBs"]
    end

    subgraph Storage["5. Storage and Distribution"]
        SQLITE["SQLite (jurisprudencia_ia.db): 4 operational tables"]
        CSV["Excel CSV Export (reporte_jurisprudencia.csv)"]
        DRIVE["Google Drive via Apps Script Webhook (drive_sync.py)"]
        REPO["GitHub Repository (main branch)"]
    end

    subgraph Delivery["6. Visualization and Uptime"]
        STREAMLIT["Streamlit Web App (visor_web.py) on Streamlit Cloud"]
        KEEP["Workflow keep_awake.yml (Playwright every 6h on ubuntu-latest)"]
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

### SQLite Database Schema and Dataset Snapshot (`jurisprudencia_ia.db`)

The embedded SQLite database (approximately 6.1 MB as of December 2026) supports incremental execution, fault recovery, and full auditability without external database hosting overhead:

| Table | Row Count (Dec 2026 snapshot) | Technical Purpose |
| :--- | :---: | :--- |
| `sentencias` | 1,725 maxims (1,628 unique rulings) | Stores each doctrinal maxim with `numero`, `sala`, `fecha`, `tema`, `extracto`, `contenido_citado`, `ratificaciones`, `archivo_origen`, `enlace`, `enlace_estado`, and `tipo_decision`, indexed by `idx_sentencias_num_sala(numero, sala)`. |
| `estado_bloques` | 17,821 chunks | Granular chunk-level execution log (`archivo`, `bloque_idx`, `total_bloques`, `estado`, `sentencias_detectadas`, `error_detalle`) enabling resumable processing and automatic recovery of failed chunks. |
| `control_web` | 6 control keys | Stores independent date cursors for daily incremental runs, historical interpretation sweeps, and completion flags. |
| `auditoria_gemini35` | 277 rulings | Tracks quality audit verdicts over rulings previously processed by lightweight models (`MANTENIDA`: 80, `INSERTADA`: 100, `CONFIRMADA_VACIA`: 59, `CORREGIDA`: 37, `ELIMINADA`: 1). |

**Verified coverage in `sentencias`:**

- **Date coverage:** rulings dated from January 19, 2000 through December 4, 2026 (latest daily cursor run: December 14, 2026).
- **Source traceability:** 1,719 records include verified official `historico.tsj.gob.ve` URLs (99.6%), and 293 include explicit precedent ratification chains.
- **Distribution by Court Chamber:** Criminal Cassation Chamber / *Sala de Casación Penal* (1,703), Constitutional Chamber / *Sala Constitucional* (21), and Plenary Chamber / *Sala Plena* (1).
- **Distribution by Decision Type:** Nullity / Sua Sponte Nullity (1,174), Granted / *Con Lugar* (212), Manifestly Unfounded / Dismissed (158), Inadmissible (45), Assumption of Jurisdiction / *Avocamiento* (42), Other / General Doctrine (24), Denied / *Sin Lugar* (23), Statutory Interpretation Appeal (22), Jurisdictional Conflict (17), and Change of Venue / *Radicación* (8).

---

## Key Technical Features

### 1. Structured Web Scraping and Document ETL
- **Direct Liferay JSON API integration:** queries TSJ endpoints (`listDayByAnoSala` and `listDecisionByFechaSala`) via `requests` and cleans court HTML using `BeautifulSoup4`, prioritizing Word-exported `WordSection1` containers.
- **Decisive section isolation:** specialized regex heuristics (`aislar_capitulo_decisorio` in `extractor_web.py`) isolate the court's substantive reasoning section immediately preceding the dispositive order, discarding factual background and party transcripts.
- **Overlapping chunking and adaptive extraction rules:** splits long rulings into 25,000-character windows with 3,000-character overlap, applies decision-specific maxim quotas (skipping extradition rulings and prioritizing nullities or granted appeals), and manages separate cursors for daily updates and historical statutory interpretation sweeps (2000-2026).
- **Local document ingestion (`extractor.py`):** extracts text from `.pdf` files with `pdfplumber` and from `.docx` paragraphs and tables with `python-docx`, writing into the same relational schema with chunk-level fault recovery.

### 2. Fault-Tolerant Multi-Provider AI Orchestrator (`llm_client.py`)
- **Three-tier provider failover:** supports multiple API keys per provider (`GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `NVIDIA_API_KEY`, plus `_2` through `_4` variants) and customizable provider ordering via `PROVIDER_ORDER`.
- **Models configured in the codebase:**
  - **Google Gemini (`google-genai`):** `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.7-flash`, and `gemini-3.6-flash` (plus `gemini-4-argon` and `gemini-4-neon` in `extractor_art452.py`, and `gemini-3.5-flash-lite` in `extractor.py`).
  - **OpenRouter (free-tier reasoning lineup):** `nvidia/nemotron-3-ultra-550b-a55b:free`, `nvidia/nemotron-3.5-super-vl:free`, `google/gemma-4-31b-it:free`, `baidu/ernie-5.5-flash-preview:free`, `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free`, `google/gemma-4-26b-a4b-it:free`, `nvidia/nemotron-3.5-lightning:free`, and `openrouter/free`.
  - **NVIDIA NIM (SSE streaming with dynamic `/v1/models` catalog validation):** `mistralai/mistral-large-4-1t-a52b`, `moonshotai/kimi-k3.1-pro`, `nvidia/nemotron-3-ultra-550b-a55b`, `nvidia/nemotron-3.5-super-vl-120b-a12b`, `z-ai/glm-5.3-flash`, `minimaxai/minimax-m3.1-flash`, `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`, `nvidia/nemotron-3.5-lightning-30b-a3b`, and `google/gemma-3-12b-it`.
- **Operational resilience:** classifies errors (`auth_or_payment`, `daily_limit`, `model_unavailable`, `busy`), applies progressive per-model and per-provider cooldowns on latency or saturation, and parses strict JSON arrays while stripping `<think>` reasoning blocks and Markdown code fences.

### 3. Semantic Deduplication, Deterministic Enrichment, and Auditing
- **Anti-duplication and precedent chaining:** compares normalized text using `difflib.SequenceMatcher`, Jaccard token overlap, and 5-word shingles (in `extractor_art452.py`). When a newer ruling reiterates an existing maxim, the pipeline updates the original precedent's `ratificaciones` field instead of inserting duplicate rows.
- **Zero-AI official URL linker (`enlazador_tsj.py`):** resolves rulings across all 7 TSJ chambers, verifies live HTTP status codes against `historico.tsj.gob.ve`, and runs idempotently by skipping already resolved records.
- **Concurrent decision classifier (`clasificador_decisiones.py`):** assigns 10 canonical decision categories using concurrent TSJ API lookups (`ThreadPoolExecutor` with 8 workers) backed by conservative rule-based fallback inference.
- **Quality auditing and atomic DB merging (`auditor_gemini35.py` and `fusionar_y_publicar.py`):** audits maxims extracted by lightweight models and safely merges the audited database, the live GitHub `main` database, and local additions without losing metadata or reverting audited verdicts.

### 4. CI/CD Automation and Multichannel Distribution
- **5 GitHub Actions workflows:** daily scheduled extraction (`0 21 * * *`, 5:00 PM Venezuela time), on-demand Art. 452 COPP targeted extraction, official URL linking, decision classification, and a 6-hour Playwright + Chromium keep-awake monitor (`keep_awake.yml`) for Streamlit Cloud.
- **Automated reporting and cloud sync:** exports `reporte_jurisprudencia.csv` (UTF-8 with BOM, `;` delimiter for Spanish Excel compatibility) and supports optional HTTPS webhook synchronization to Google Drive via Google Apps Script (`drive_sync.py`).

### 5. Interactive Streamlit Web Application (`visor_web.py`)
- **Real-time search and multi-facet filtering:** instant search across legal topic, doctrinal summary, verbatim quote, ratification history, and ruling number, combined with Chamber and Decision Type filters (sidebar dropdowns, clickable distribution buttons, and one-click `st.pills` with live counts).
- **Legal research UX:** adaptive light and dark theme support via native Streamlit CSS variables, chronological sorting (newest or oldest first), configurable pagination (20, 50, 100, or All), aggregate metrics, and one-click CSV export of the active filtered view.
- **Drafting productivity:** embedded JavaScript clipboard actions copy the formatted verbatim quote, formal ruling citation metadata, or both in a single click, alongside a direct link to the official TSJ source document.

---

## Repository Structure

```text
Jurisprudencia-para-Sala-Penal/
├── .github/
│   └── workflows/
│       ├── extractor_diario.yml         # Scheduled daily pipeline (21:00 UTC, self-hosted)
│       ├── extractor_art452.yml         # On-demand Art. 452 COPP extractor (self-hosted)
│       ├── enlazador_tsj.yml            # Batch official TSJ URL verification (no AI keys)
│       ├── clasificador_decisiones.yml  # Batch decision-type classification (no AI keys)
│       └── keep_awake.yml               # 6-hour Playwright monitor for Streamlit Cloud
├── assets/                              # Real screenshots of the Streamlit web viewer (PNG)
├── visor_web.py                         # Interactive Streamlit web viewer
├── extractor_web.py                     # TSJ API/HTML scraper and AI maxim extractor
├── extractor.py                         # Local PDF and DOCX jurisprudence extractor
├── extractor_art452.py                  # Targeted cassation doctrine extractor (Art. 452 COPP)
├── llm_client.py                        # Multi-provider LLM router (Gemini, OpenRouter, NVIDIA NIM)
├── enlazador_tsj.py                     # Official TSJ URL resolver and HTTP verifier
├── clasificador_decisiones.py           # Concurrent deterministic decision-type classifier
├── auditor_gemini35.py                  # Higher-tier LLM quality auditor for prior extractions
├── fusionar_y_publicar.py               # Atomic multi-source SQLite merger and GitHub publisher
├── drive_sync.py                        # Google Drive CSV synchronization via Apps Script webhook
├── jurisprudencia_ia.db                 # SQLite database with maxims and control tables
├── reporte_jurisprudencia.csv           # Excel-compatible tabular export (UTF-8 BOM, ';')
├── requirements.txt                     # Core web extraction pipeline dependencies
├── iniciar_visor.bat                    # Windows local launcher for the Streamlit viewer
├── iniciar_auditor_35.bat               # Windows local launcher for the quality auditor
├── README.md                            # Documentation in Spanish
└── README.en.md                         # Documentation in English (this file)
```

---

## Local Installation and Usage

### Prerequisites

- Python 3.11 or higher.
- Git (for cloning the repository and using GitHub sync workflows).
- At least one API key from Google AI Studio (Gemini), OpenRouter, or NVIDIA NIM if running AI extraction or auditing scripts. The Streamlit viewer, URL linker, and decision classifier run without any AI API keys.

### 1. Clone the Repository and Install Dependencies

```bash
git clone https://github.com/lesterbracovich-bit/Jurisprudencia-para-Sala-Penal.git
cd Jurisprudencia-para-Sala-Penal
```

Create and activate a virtual environment:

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

Install dependencies according to the modules you intend to run:

```bash
# Core web extraction dependencies (listed in requirements.txt)
pip install -r requirements.txt

# Additional packages required to run the Streamlit viewer locally (visor_web.py)
pip install streamlit pandas

# Additional packages required to ingest local PDF and DOCX documents (extractor.py)
pip install pdfplumber python-docx
```

### 2. Configure Environment Variables (Optional for Extraction and Sync)

Set variables in your shell environment, in GitHub Actions Secrets, or in a local `.env` file (never commit real credentials):

| Variable | Used By | Description |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` (and `_2` to `_4`) | AI Extraction / Audit | Google AI Studio key(s) for `google-genai`. |
| `OPENROUTER_API_KEY` (and `_2` to `_4`) | AI Fallback (Tier 2) | OpenRouter key(s) for free-tier fallback models. |
| `NVIDIA_API_KEY` (and `_2` to `_4`) | AI Fallback (Tier 3) | NVIDIA NIM key(s) (`build.nvidia.com`). |
| `PROVIDER_ORDER` | Optional | Custom provider priority order (default: `gemini,openrouter,nvidia`). |
| `DRIVE_WEBHOOK_URL` | Optional (`drive_sync.py`) | Google Apps Script Web App deployment URL (`/exec`). |
| `DRIVE_WEBHOOK_TOKEN` | Optional (`drive_sync.py`) | Shared secret token validated by the Apps Script webhook. |
| `DRIVE_FILENAME` | Optional (`drive_sync.py`) | Target CSV filename in Google Drive. |

### 3. Run Commands

**Launch the interactive Streamlit web viewer:**

```bash
python -m streamlit run visor_web.py
```

On Windows, you can also launch it via `iniciar_visor.bat`.

**Run automated web extraction from the TSJ portal:**

```bash
# Automatic incremental mode (processes new dates and continues historical sweep if up to date)
python extractor_web.py

# Controlled execution examples
python extractor_web.py --fecha 23/10/2026
python extractor_web.py --mes 10
python extractor_web.py --desde 01/10/2026
python extractor_web.py --historico
```

**Run companion utilities:**

```bash
# Extract jurisprudence from local PDF and DOCX files inside Documentos_Jurisprudencia/
python extractor.py

# Resolve and verify official TSJ source URLs (no AI API keys required)
python enlazador_tsj.py

# Classify rulings by decision type via TSJ API and rule fallback (no AI API keys required)
python clasificador_decisiones.py

# Extract targeted Art. 452 COPP maxims (supports --solo-escaneo and --reprocesar)
python extractor_art452.py

# Audit prior extractions and merge results into jurisprudencia_ia.db
python auditor_gemini35.py
python fusionar_y_publicar.py
```

---

## Screenshots

### Main Jurisprudence Viewer and Real-Time Search
![TSJ Jurisprudence Web Viewer Overview](assets/visor_principal.png)

### Sidebar Filters, Chamber Distribution, and Dataset Metrics
![Sidebar Filters and Dataset Statistics](assets/filtros_estadisticas.png)

### 1. Nullity Ruling Card (Verbatim Quote, Ratification Chain, and One-Click Copy)
**Ruling No. 465 (Oct 2, 2026) | Criminal Cassation Chamber | Decision Type: Nullity / Sua Sponte Nullity**

Example of absolute nullity due to lack of reasoning and failure to establish proven facts in detail, highlighting bidirectional precedent tracking (`Ratifica a` and `Ratificada por`), verbatim quotation, one-click clipboard copy controls, and the verified official TSJ source link.

![Nullity Criterion: Ruling No. 465](assets/criterio_nulidad.png)

### 2. Cassation Appeal Granted (Con Lugar)
**Ruling No. 513 (Dec 10, 2004) | Criminal Cassation Chamber | Decision Type: Granted (Con Lugar)**

Example of a criminal cassation appeal declared granted (`Con Lugar`) under Articles 331, 437, and 447(2) of Venezuela's Criminal Procedure Code (COPP), affirming that the trial-opening order is non-appealable and vacating the appellate decision.

![Granted Cassation Appeal: Ruling No. 513](assets/criterio_casacion_con_lugar.png)

### 3. Novel Criterion: Procedural Fraud via Simulated Trial Continuity
**Ruling No. 668 (Nov 24, 2026) | Criminal Cassation Chamber | Decision Type: Nullity / Sua Sponte Nullity**

Recent November 2026 doctrine classifying empty "incidental" hearings used to mechanically invoke Article 319 COPP as procedural fraud designed to simulate continuity and evade mandatory trial-interruption rules after a 10-day suspension (Article 320 COPP).

![Novel Procedural Fraud Criterion: Ruling No. 668](assets/criterio_novedoso_fraude_procesal.png)

### 4. Novel Criterion: Constitutional and Treaty Limits on Amnesty
**Ruling No. 636 (Nov 16, 2026) | Criminal Cassation Chamber | Decision Type: Denied (Sin Lugar)**

Recent November 2026 ruling applying conventionality control and constitutional supremacy (Article 23 and the Inter-American Convention of Belém do Pará) to establish violence against women as an absolute constitutional and treaty barrier against granting amnesty.

![Novel Amnesty and Conventionality Control Criterion: Ruling No. 636](assets/criterio_novedoso_amnistia.png)

### Automated GitHub Actions Workflows
![Automated GitHub Actions Workflows](assets/acciones_github.png)
