#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Cliente Unificado de IA con Respaldo Multi-Proveedor y Multi-Clave
==================================================================
Soporta Google Gemini (`google-genai`), OpenRouter (`chat/completions`) y
NVIDIA NIM (`integrate.api.nvidia.com`), permitiendo configurar una o más
API keys por proveedor y conmutar automáticamente cuando un modelo o proveedor
alcanza su cuota diaria (429), se satura (500/503) o falla por autenticación.
"""

from dataclasses import dataclass
import json
import os
import re
import ssl
import sys
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.request

import requests

try:
    from google import genai
except ImportError:
    genai = None


OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_CHAT_URL = f"{OPENROUTER_BASE_URL}/chat/completions"
OPENROUTER_KEY_URL = f"{OPENROUTER_BASE_URL}/key"

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
NVIDIA_CHAT_URL = f"{NVIDIA_BASE_URL}/chat/completions"
NVIDIA_MODELS_URL = f"{NVIDIA_BASE_URL}/models"
NVIDIA_STREAM_TIMEOUT_SECONDS = 120.0
GEMINI_TIMEOUT_MS = 120_000
DEFAULT_PROVIDER_ORDER = ("gemini", "openrouter", "nvidia")
SLOW_RESPONSE_SECONDS = 90.0
VERY_SLOW_RESPONSE_SECONDS = 135.0
SLOT_COOLDOWN_SECONDS = 300.0
PROVIDER_COOLDOWN_SECONDS = 600.0

# Modelos Gemini en orden de preferencia (Google AI Studio - prioriza calidad en tier gratuito)
PREFERRED_GEMINI_MODELS = [
    "gemini-4-hydrogen",       # Mayor capacidad de pensamiento, análisis jurídico y precisión gratuita
    "gemini-3.8-flash",        # Respaldo de alta capacidad en serie 3.x
    "gemini-3.6-flash",        # Respaldo confiable adicional
    "gemini-3-flash-preview",  # Respaldo adicional serie 3 (sin variantes flash-lite)
]

# Modelos gratuitos en OpenRouter ordenados por capacidad de razonamiento y comprensión jurídica
PREFERRED_OPENROUTER_MODELS = [
    "nvidia/nemotron-3-ultra-550b-a55b:free",           # 550B (55B activos), razonamiento avanzado y contexto 1M
    "nvidia/nemotron-3.5-super-vl:free",                # 120B (12B activos), razonamiento por defecto y contexto 1M
    "google/gemma-4-31b-it:free",                       # 31B denso con Thinking Mode y sólido español (262K)
    "baidu/ernie-5.5-flash-preview:free",               # 280B (14B activos), razonamiento interno forzado (1M)
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",  # 30B (3B activos) dedicado a razonamiento
    "google/gemma-4-26b-a4b-it:free",                   # 26B (3.8B activos), respaldo veloz competente
    "nvidia/nemotron-3.5-lightning:free",               # 30B (3B activos), respaldo rápido ligero
    "openrouter/free",                                  # Enrutador dinámico de último recurso
]

# Modelos en NVIDIA NIM (build.nvidia.com) ordenados por capacidad de pensamiento y análisis jurídico
PREFERRED_NVIDIA_MODELS = [
    "mistralai/mistral-large-4-1t-a52b",          # ~1T (52B activos), destacado en razonamiento legal y español
    "moonshotai/kimi-k3.1-pro",                   # ~2.8T (104B activos), razonamiento profundo de frontera
    "nvidia/nemotron-3-ultra-550b-a55b",          # 550B (55B activos), análisis complejo en contexto largo
    "nvidia/nemotron-3.5-super-vl-120b-a12b",     # 120B (12B activos), razonamiento documental
    "z-ai/glm-5.3-flash",                         # 320B (18B activos), sólido respaldo MoE de gran escala
    "minimaxai/minimax-m3.1-flash",               # Respaldo MoE competente
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",  # 30B (3B activos) dedicado a razonamiento
    "nvidia/nemotron-3.5-lightning-30b-a3b",      # 30B (3B activos), respaldo rápido
    "google/gemma-3-12b-it",                      # 12B denso de último respaldo
]

PLACEHOLDER_KEYS = {
    "",
    "none",
    "null",
    "tu_clave_api_aqui",
    "tu_clave_openrouter_aqui",
    "tu_clave_nvidia_aqui",
}


class LimiteDiarioExcedidoError(Exception):
    """Excepción lanzada cuando se agota la cuota en todos los proveedores/claves activos."""


class ProviderHTTPError(Exception):
    """Error HTTP normalizado para respuestas de proveedores REST (OpenRouter)."""

    def __init__(self, status_code: int, message: str, provider: str = "openrouter", headers: Optional[dict] = None):
        self.status_code = status_code
        self.message = message
        self.provider = provider
        self.headers = headers or {}
        super().__init__(f"HTTP {status_code} ({provider}): {message}")


@dataclass
class ModelSlot:
    """Representa una combinación concreta de proveedor, clave y modelo."""

    provider: str
    model: str
    key_index: int
    key_label: str
    is_free_openrouter: bool = False
    verified: bool = False
    exhausted: bool = False
    consecutive_busy: int = 0
    consecutive_slow: int = 0
    demoted: bool = False
    cooldown_until: float = 0.0

    @property
    def display_name(self) -> str:
        prefix = f"{self.provider}:" if self.provider in ("openrouter", "nvidia") else ""
        suffix = f" [{self.key_label}]" if self.key_index > 0 else ""
        return f"{prefix}{self.model}{suffix}"


def _parse_provider_order(raw_order: Optional[str]) -> tuple[str, ...]:
    """Normaliza el orden de proveedores asegurando que los tres queden incluidos."""
    ordered: list[str] = []
    if raw_order:
        for item in re.split(r"[,;\s]+", raw_order.strip().lower()):
            if item in DEFAULT_PROVIDER_ORDER and item not in ordered:
                ordered.append(item)
    for item in DEFAULT_PROVIDER_ORDER:
        if item not in ordered:
            ordered.append(item)
    return tuple(ordered)


def collect_api_keys(primary_var: str, extra_vars: tuple[str, ...] = (), inline_default: str = "") -> list[str]:
    """
    Lee una o más API keys desde variables de entorno (separadas por comas,
    punto y coma o saltos de línea) y elimina duplicados/marcadores vacíos.
    """
    raw_values = []
    for var_name in (primary_var, *extra_vars):
        val = os.environ.get(var_name, "").strip()
        if val:
            raw_values.append(val)
    if not raw_values and inline_default:
        raw_values.append(inline_default.strip())

    keys: list[str] = []
    seen: set[str] = set()
    for block in raw_values:
        for item in re.split(r"[,;\r\n]+", block):
            cleaned = item.strip()
            if not cleaned or cleaned.lower() in PLACEHOLDER_KEYS:
                continue
            if cleaned not in seen:
                seen.add(cleaned)
                keys.append(cleaned)
    return keys


def _short_error(exc: Exception, limit: int = 95) -> str:
    """Formatea un resumen de error en una sola línea legible para logs."""
    msg = re.sub(r"\s+", " ", str(exc)).strip()
    if len(msg) > limit:
        msg = msg[: limit - 3] + "..."
    name = type(exc).__name__
    return f"{name}: {msg}" if msg else name


def _is_transient_probe_error(exc: Exception) -> bool:
    """Indica si un fallo durante la verificación inicial merece un reintento breve."""
    text = f"{type(exc).__name__} {exc}".lower()
    return any(
        token in text
        for token in ("servererror", "500", "502", "503", "504", "unavailable", "timeout", "timed out")
    )


def parse_json_list(raw_text: str) -> Optional[list[Any]]:
    """
    Extrae una lista JSON desde la respuesta cruda de un modelo.
    Soporta bloques <think>...</think>, fences markdown, arreglos envueltos en dict
    y texto previo con corchetes como [sic].
    """
    if not raw_text:
        return None

    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    def _unwrap(parsed: Any) -> Optional[list[Any]]:
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            for key in ("maximas", "sentencias", "resultados", "items", "data"):
                val = parsed.get(key)
                if isinstance(val, list):
                    return val
            list_values = [v for v in parsed.values() if isinstance(v, list)]
            if len(list_values) == 1:
                return list_values[0]
        return None

    try:
        unwrapped = _unwrap(json.loads(cleaned))
        if unwrapped is not None:
            return unwrapped
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    first_empty: Optional[list[Any]] = None
    for idx, ch in enumerate(cleaned):
        if ch not in "[{":
            continue
        try:
            obj, _ = decoder.raw_decode(cleaned[idx:])
        except json.JSONDecodeError:
            continue
        unwrapped = _unwrap(obj)
        if unwrapped is not None:
            if unwrapped and all(isinstance(item, dict) for item in unwrapped):
                return unwrapped
            if not unwrapped and first_empty is None:
                first_empty = unwrapped

    return first_empty


def _classify_error(slot: ModelSlot, exc: Exception) -> str:
    """
    Clasifica errores de Gemini y OpenRouter en:
      - 'auth_or_payment': clave inválida, revocada o sin créditos (401/402/403)
      - 'daily_limit': cuota diaria agotada (RPD)
      - 'model_unavailable': modelo inexistente o sin endpoints (404)
      - 'busy': saturación temporal, RPM 429, 500/502/503/504 o timeout
      - 'other': otro error inesperado
    """
    status = getattr(exc, "status_code", None)
    text = str(exc)
    low = text.lower()

    if status in (401, 402, 403) or any(
        k in low
        for k in (
            "api_key_invalid",
            "api key not valid",
            "permission_denied",
            "unauthorized",
            "invalid api key",
            "insufficient credits",
            "more credits, or fewer max_tokens",
        )
    ):
        return "auth_or_payment"

    if slot.provider == "gemini":
        if any(
            k in low
            for k in (
                "limit: 20",
                "generate content requests per day limit exceeded",
                "free_tier_requests",
                "per day limit exceeded",
                "requests_per_day",
                "requests per day",
            )
        ):
            return "daily_limit"
    elif slot.provider == "openrouter":
        if any(
            k in low
            for k in (
                "free-models-per-day",
                "requests per day",
                "per-day",
                "daily limit",
                "free model daily",
            )
        ):
            return "daily_limit"
    else:
        if any(
            k in low
            for k in (
                "requests per day",
                "daily limit",
                "credits exhausted",
                "quota exceeded",
            )
        ):
            return "daily_limit"

    if status == 404 or any(
        k in low
        for k in (
            "not found",
            "no endpoints found",
            "is not supported for generatecontent",
            "not a valid model",
            "invalid model",
        )
    ):
        return "model_unavailable"

    if status in (408, 429, 500, 502, 503, 504) or any(
        k in low
        for k in (
            "503",
            "unavailable",
            "429",
            "resource_exhausted",
            "servererror",
            "overloaded",
            "rate limit",
            "timeout",
            "timed out",
            "connection",
        )
    ):
        return "busy"

    return "other"


class MultiProviderClient:
    """Orquestador de modelos Gemini + OpenRouter + NVIDIA NIM con rotación automática."""

    def __init__(
        self,
        gemini_keys: list[str],
        openrouter_keys: list[str],
        nvidia_keys: Optional[list[str]] = None,
        gemini_models: Optional[list[str]] = None,
        openrouter_models: Optional[list[str]] = None,
        nvidia_models: Optional[list[str]] = None,
        timeout_ms: Optional[int] = 180000,
        provider_order: Optional[tuple[str, ...] | list[str]] = None,
    ):
        self.gemini_keys = gemini_keys
        self.openrouter_keys = openrouter_keys
        self.nvidia_keys = list(nvidia_keys or [])
        self.gemini_models = list(gemini_models or PREFERRED_GEMINI_MODELS)
        self.openrouter_models = list(openrouter_models or PREFERRED_OPENROUTER_MODELS)
        self.nvidia_models = list(nvidia_models or PREFERRED_NVIDIA_MODELS)
        self.provider_order = _parse_provider_order(
            ",".join(provider_order) if provider_order else None
        )
        self.timeout_seconds = (timeout_ms / 1000.0) if timeout_ms else 180.0
        self.gemini_clients: list[Any] = []
        self.slots: list[ModelSlot] = []
        self.primary_label: str = ""
        self.fallback_label: str = ""
        self._http = requests.Session()
        self._ssl_ctx = ssl.create_default_context()
        self._usage_stats: dict[tuple[str, int, str], dict[str, int]] = {}
        self._provider_cooldown_until: dict[str, float] = {}
        self._provider_slow_streak: dict[str, int] = {}

        gemini_timeout_ms = min(timeout_ms, GEMINI_TIMEOUT_MS) if timeout_ms else GEMINI_TIMEOUT_MS
        for key in self.gemini_keys:
            if genai is None:
                raise ImportError("Falta la librería 'google-genai'. Instálala con: pip install google-genai")
            # Desactivar reintentos internos del SDK (5 intentos ocultos) para conmutar rápido entre modelos/APIs
            http_opts: dict[str, Any] = {
                "timeout": gemini_timeout_ms,
                "retry_options": {"attempts": 1},
            }
            try:
                self.gemini_clients.append(genai.Client(api_key=key, http_options=http_opts))
            except TypeError:
                self.gemini_clients.append(genai.Client(api_key=key, http_options={"timeout": gemini_timeout_ms}))

    def _record_usage(self, provider: str, key_index: int, model: str, is_probe: bool, ok: bool) -> None:
        key = (provider, key_index, model)
        entry = self._usage_stats.setdefault(
            key,
            {"sent": 0, "probes": 0, "probe_ok": 0, "extract_ok": 0, "errors": 0},
        )
        entry["sent"] += 1
        if is_probe:
            entry["probes"] += 1
            if ok:
                entry["probe_ok"] += 1
            else:
                entry["errors"] += 1
        else:
            if ok:
                entry["extract_ok"] += 1
            else:
                entry["errors"] += 1

    def _invoke_gemini(self, key_index: int, model: str, prompt: str, is_probe: bool = False) -> str:
        try:
            response = self.gemini_clients[key_index].models.generate_content(
                model=model,
                contents=prompt,
            )
            text = (response.text or "").strip()
            self._record_usage("gemini", key_index, model, is_probe=is_probe, ok=bool(text))
            return text
        except Exception:
            self._record_usage("gemini", key_index, model, is_probe=is_probe, ok=False)
            raise

    def _system_ssl_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        payload: Optional[dict[str, Any]] = None,
        timeout: float = 30.0,
    ) -> tuple[int, str, dict[str, str]]:
        """Ejecuta una petición HTTP usando el almacén de certificados del sistema (Windows/Linux)."""
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        is_stream = bool(payload and payload.get("stream"))
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=self._ssl_ctx) as resp:
                if is_stream:
                    # Leer línea a línea evita timeouts del gateway proxy y reinicia el timeout por chunk
                    chunks = [raw_line.decode("utf-8", errors="replace") for raw_line in resp]
                    body = "".join(chunks)
                else:
                    body = resp.read().decode("utf-8", errors="replace")
                return resp.status, body, dict(resp.headers)
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", errors="replace")
            return err.code, body, dict(err.headers or {})

    @staticmethod
    def _extract_openai_error(status_code: int, raw_text: str) -> str:
        err_msg = raw_text[:300]
        try:
            body = json.loads(raw_text)
            err_obj = body.get("error") or {}
            if isinstance(err_obj, dict):
                meta_raw = ((err_obj.get("metadata") or {}).get("raw")) or ""
                msg = err_obj.get("message") or err_msg
                return f"{msg} ({meta_raw})" if meta_raw and meta_raw not in msg else msg
            if isinstance(err_obj, str):
                return err_obj
            if body.get("detail"):
                return str(body["detail"])
        except ValueError:
            pass
        return err_msg

    @staticmethod
    def _extract_content_text(content: Any) -> str:
        if isinstance(content, list):
            return "".join(p.get("text", "") for p in content if isinstance(p, dict))
        return content or ""

    @classmethod
    def _extract_openai_content_from_json(cls, data: dict[str, Any]) -> str:
        choices = data.get("choices") or []
        if not choices:
            return ""
        msg = choices[0].get("message") or {}
        return cls._extract_content_text(msg.get("content")).strip()

    def _extract_openai_content(self, provider: str, raw_body: str) -> str:
        """Extrae texto desde una respuesta JSON estándar o un stream SSE (data: ...)."""
        try:
            data = json.loads(raw_body)
            if isinstance(data, dict) and data.get("error"):
                raise ProviderHTTPError(502, self._extract_openai_error(502, raw_body), provider=provider)
            return self._extract_openai_content_from_json(data)
        except ValueError:
            pass

        parts: list[str] = []
        for line in raw_body.splitlines():
            stripped = line.strip()
            if not stripped.startswith("data:"):
                continue
            payload_str = stripped[5:].strip()
            if payload_str == "[DONE]":
                break
            try:
                chunk = json.loads(payload_str)
            except ValueError:
                continue
            if isinstance(chunk, dict) and chunk.get("error"):
                raise ProviderHTTPError(502, self._extract_openai_error(502, payload_str), provider=provider)
            choices = chunk.get("choices") or []
            if choices:
                msg_or_delta = choices[0].get("delta") or choices[0].get("message") or {}
                piece = self._extract_content_text(msg_or_delta.get("content"))
                if piece:
                    parts.append(piece)
        return "".join(parts).strip()

    def _invoke_openai_compatible(
        self,
        provider: str,
        key_index: int,
        model: str,
        prompt: str,
        is_probe: bool = False,
    ) -> str:
        is_nvidia_stream = provider == "nvidia" and not is_probe
        if provider == "openrouter":
            api_key = self.openrouter_keys[key_index]
            url = OPENROUTER_CHAT_URL
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/tsj-jurisprudencia",
                "X-Title": "Extractor Jurisprudencia TSJ",
            }
            use_system_ssl = True
        elif provider == "nvidia":
            api_key = self.nvidia_keys[key_index]
            url = NVIDIA_CHAT_URL
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json" if is_nvidia_stream else "application/json",
            }
            use_system_ssl = True
        else:
            raise ValueError(f"Proveedor OpenAI-compatible desconocido: {provider}")

        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            "max_tokens": 2048 if is_probe else 8192,
        }
        if provider == "openrouter":
            payload["reasoning"] = {"effort": "low" if is_probe else "high"}
        if is_nvidia_stream:
            payload["stream"] = True

        if is_probe:
            req_timeout = 30
        elif is_nvidia_stream:
            req_timeout = min(self.timeout_seconds, NVIDIA_STREAM_TIMEOUT_SECONDS)
        else:
            req_timeout = self.timeout_seconds

        def _send(body_payload: dict[str, Any]) -> tuple[int, str, dict[str, str]]:
            if use_system_ssl:
                return self._system_ssl_request("POST", url, headers, body_payload, timeout=req_timeout)
            resp = self._http.post(url, headers=headers, json=body_payload, timeout=req_timeout)
            raw_body = resp.text if getattr(resp, "text", "") else json.dumps(resp.json())
            return resp.status_code, raw_body, dict(resp.headers)

        try:
            status_code, raw_body, resp_headers = _send(payload)
            if status_code >= 400:
                err_msg = self._extract_openai_error(status_code, raw_body)
                if (
                    status_code == 400
                    and ("reasoning" in err_msg.lower() or "effort" in err_msg.lower())
                    and payload.pop("reasoning", None) is not None
                ):
                    status_code, raw_body, resp_headers = _send(payload)
                elif status_code == 400 and "stream" in err_msg.lower() and payload.pop("stream", None):
                    status_code, raw_body, resp_headers = _send(payload)
                if status_code >= 400:
                    raise ProviderHTTPError(status_code, err_msg, provider=provider, headers=resp_headers)

            text = self._extract_openai_content(provider, raw_body)
            self._record_usage(provider, key_index, model, is_probe=is_probe, ok=bool(text))
            return text
        except Exception:
            self._record_usage(provider, key_index, model, is_probe=is_probe, ok=False)
            raise

    def _invoke_openrouter(self, key_index: int, model: str, prompt: str, is_probe: bool = False) -> str:
        return self._invoke_openai_compatible("openrouter", key_index, model, prompt, is_probe=is_probe)

    def _fetch_nvidia_catalog(self) -> set[str]:
        """Consulta el catálogo público de NVIDIA NIM (/v1/models) usando SSL del sistema."""
        try:
            status_code, body, _ = self._system_ssl_request(
                "GET",
                NVIDIA_MODELS_URL,
                headers={"Accept": "application/json"},
                timeout=15,
            )
            if status_code == 200:
                data = json.loads(body).get("data") or []
                return {m.get("id", "") for m in data if isinstance(m, dict) and m.get("id")}
        except Exception:
            pass
        return set()

    def _validate_openrouter_key(self, key_index: int) -> tuple[bool, str]:
        """Valida una API key de OpenRouter usando GET /api/v1/key sin gastar cuota de inferencia."""
        api_key = self.openrouter_keys[key_index]
        try:
            status_code, raw_body, _ = self._system_ssl_request(
                "GET",
                OPENROUTER_KEY_URL,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=15,
            )
        except Exception as exc:
            return True, f"no se pudo consultar /key ({_short_error(exc, 50)}); se deja en reserva"

        if status_code in (401, 403):
            return False, f"clave inválida o rechazada (HTTP {status_code})"
        if status_code >= 400:
            return True, f"aviso HTTP {status_code} al consultar /key; se deja en reserva"

        try:
            data = (json.loads(raw_body) or {}).get("data") or {}
        except ValueError:
            return True, "clave válida"

        details = []
        if data.get("is_free_tier") is True:
            details.append("tier gratuito")
        elif data.get("is_free_tier") is False:
            details.append("con créditos")

        rem = data.get("limit_remaining")
        if rem is not None:
            details.append(f"límite restante: ${rem}")

        daily = data.get("free_model_daily_requests")
        if isinstance(daily, dict) and "remaining" in daily and "limit" in daily:
            details.append(f"{daily['remaining']}/{daily['limit']} req/día gratis")

        summary = ", ".join(details) if details else "clave válida"
        return True, summary

    def _probe_call(self, fn: Callable[[], str], label: str) -> tuple[bool, str]:
        """Ejecuta una prueba de disponibilidad con 1 reintento breve ante errores 500/503."""
        for attempt in range(2):
            try:
                text = fn()
                if text:
                    return True, ""
                last_err = "respuesta vacía"
            except Exception as exc:
                last_err = _short_error(exc)
                if attempt == 0 and _is_transient_probe_error(exc):
                    time.sleep(2)
                    continue
                return False, last_err
        return False, last_err

    def _probe_gemini_key(self, key_index: int) -> list[ModelSlot]:
        label = f"Gemini #{key_index + 1}"
        found: list[ModelSlot] = []
        skipped_models: set[str] = set()
        key_rejected = False
        for model_name in self.gemini_models:
            tag = f"{model_name}" if key_index == 0 else f"{model_name} [{label}]"
            print(f"  Probando modelo: {tag} ...", end=" ", flush=True)
            ok, err = self._probe_call(
                lambda m=model_name: self._invoke_gemini(key_index, m, "Responde solo: OK", is_probe=True),
                tag,
            )
            if ok:
                print("✔ disponible", flush=True)
                found.append(ModelSlot("gemini", model_name, key_index, label, verified=True))
                if len(found) >= 2:
                    break
            else:
                print(f"✘ ({err})", flush=True)
                skipped_models.add(model_name)
                low_err = err.lower()
                if any(
                    k in low_err
                    for k in (
                        "401",
                        "403",
                        "api_key_invalid",
                        "api key not valid",
                        "permission_denied",
                        "unauthorized",
                    )
                ):
                    key_rejected = True
                    break

        if key_rejected:
            return []

        if found:
            probed_names = {s.model for s in found} | skipped_models
            extra_slots = [
                ModelSlot("gemini", m, key_index, label, verified=False)
                for m in self.gemini_models
                if m not in probed_names
            ]
            if extra_slots:
                print(
                    f"  ➕ {label}: +{len(extra_slots)} modelo(s) Gemini adicionales en reserva",
                    flush=True,
                )
            return found + extra_slots

        # Búsqueda dinámica en la cuenta si ningún modelo preferido de Gemini respondió
        print(f"\n  Buscando modelos Gemini dinámicamente en {label}...", flush=True)
        skip_tokens = (
            "embedding",
            "tts",
            "audio",
            "image",
            "robotics",
            "veo",
            "lyria",
            "aqa",
            "flash-lite",
            "-lite",
            "gemini-3.5",
            "gemini-2.5",
            "gemini-2.0",
            "gemini-1.5",
            "argon",
            "neon",
            "carbon",
        )
        try:
            checked = 0
            for m in self.gemini_clients[key_index].models.list():
                name = getattr(m, "name", "") or ""
                low = name.lower()
                if "gemini" not in low or any(tok in low for tok in skip_tokens):
                    continue
                short = name.replace("models/", "")
                if short in self.gemini_models:
                    continue
                checked += 1
                if checked > 8:
                    break
                print(f"  Probando dinámico: {short} ...", end=" ", flush=True)
                ok, err = self._probe_call(
                    lambda s=short: self._invoke_gemini(key_index, s, "Responde solo: OK", is_probe=True),
                    short,
                )
                if ok:
                    print("✔ disponible", flush=True)
                    found.append(ModelSlot("gemini", short, key_index, label, verified=True))
                    if len(found) >= 2:
                        break
                else:
                    print(f"✘ ({err})", flush=True)
        except Exception as exc:
            print(f"  ⚠ Error al listar modelos en {label}: {_short_error(exc)}", flush=True)

        return found

    def _probe_openai_provider_slots(self, provider_title: str, provider: str, slots: list[ModelSlot]) -> list[ModelSlot]:
        """Verifica en orden los slots de un proveedor OpenAI-compatible hasta confirmar uno operativo."""
        print(f"\n  🌐 Verificando modelos disponibles en {provider_title}...", flush=True)
        verified: list[ModelSlot] = []
        remaining: list[ModelSlot] = []
        for slot in slots:
            if slot.exhausted:
                continue
            if verified:
                remaining.append(slot)
                continue
            print(f"  Probando {provider_title}: {slot.display_name} ...", end=" ", flush=True)
            ok, err = self._probe_call(
                lambda s=slot: self._invoke_openai_compatible(
                    provider, s.key_index, s.model, "Responde solo: OK", is_probe=True
                ),
                slot.display_name,
            )
            if ok:
                print("✔ disponible", flush=True)
                slot.verified = True
                verified.append(slot)
            else:
                print(f"✘ ({err})", flush=True)
                low_err = err.lower()
                if any(k in low_err for k in ("401", "402", "403", "unauthorized", "credits", "api key")):
                    slot.exhausted = True
                    for other in slots:
                        if other.key_index == slot.key_index:
                            other.exhausted = True
                elif any(k in low_err for k in ("404", "not found", "invalid model", "no endpoints")):
                    slot.exhausted = True
        return verified + [s for s in remaining if not s.exhausted]

    def _prepare_gemini_slots(self, probe: bool) -> list[ModelSlot]:
        slots: list[ModelSlot] = []
        has_verified = False
        for idx in range(len(self.gemini_keys)):
            if not probe or has_verified:
                label = f"Gemini #{idx + 1}"
                for m in self.gemini_models:
                    slots.append(ModelSlot("gemini", m, idx, label, verified=False))
                continue
            found = self._probe_gemini_key(idx)
            if any(s.verified for s in found):
                has_verified = True
            slots.extend(found)
        return slots

    def _prepare_openrouter_slots(self, probe: bool) -> list[ModelSlot]:
        slots: list[ModelSlot] = []
        for idx in range(len(self.openrouter_keys)):
            label = f"OpenRouter #{idx + 1}"
            valid, summary = self._validate_openrouter_key(idx)
            icon = "🔑" if valid else "⚠️"
            print(f"  {icon} {label}: {summary}", flush=True)
            if not valid:
                continue
            for m in self.openrouter_models:
                slots.append(
                    ModelSlot(
                        provider="openrouter",
                        model=m,
                        key_index=idx,
                        key_label=label,
                        is_free_openrouter=(m.endswith(":free") or m == "openrouter/free"),
                        verified=False,
                    )
                )
        if probe and slots:
            slots = self._probe_openai_provider_slots("OpenRouter", "openrouter", slots)
        return slots

    def _prepare_nvidia_slots(self, probe: bool) -> list[ModelSlot]:
        slots: list[ModelSlot] = []
        if not self.nvidia_keys:
            return slots
        catalog = self._fetch_nvidia_catalog()
        modelos_nv = [m for m in self.nvidia_models if not catalog or m in catalog]
        if not modelos_nv:
            modelos_nv = list(self.nvidia_models)
        for idx in range(len(self.nvidia_keys)):
            label = f"NVIDIA #{idx + 1}"
            print(
                f"  🔑 NVIDIA NIM #{idx + 1}: clave en reserva ({len(modelos_nv)} modelo(s) listos)",
                flush=True,
            )
            for m in modelos_nv:
                slots.append(
                    ModelSlot(
                        provider="nvidia",
                        model=m,
                        key_index=idx,
                        key_label=label,
                        verified=False,
                    )
                )
        if probe and slots:
            slots = self._probe_openai_provider_slots("NVIDIA NIM", "nvidia", slots)
        return slots

    def select_models(self) -> tuple[str, str]:
        """
        Verifica los modelos disponibles según el orden de proveedores configurado
        y prepara los respaldos escalonados sin gastar peticiones de reserva si ya hay capa previa.
        """
        self.slots = []
        self._provider_cooldown_until.clear()
        self._provider_slow_streak.clear()
        has_verified_prior = False

        builders = {
            "gemini": self._prepare_gemini_slots,
            "openrouter": self._prepare_openrouter_slots,
            "nvidia": self._prepare_nvidia_slots,
        }
        for provider in self.provider_order:
            prepared = builders[provider](not has_verified_prior)
            self.slots.extend(prepared)
            if any(s.verified and not s.exhausted for s in prepared):
                has_verified_prior = True

        active = self.active_slots()

        if not active:
            print("\n❌ No se encontró ningún modelo disponible (Gemini, OpenRouter ni NVIDIA NIM).")
            sys.exit(1)

        if not any(s.verified for s in active):
            print("\n❌ No se pudo verificar ningún modelo operativo en los proveedores configurados.")
            sys.exit(1)

        self.primary_label = active[0].display_name
        self.fallback_label = active[1].display_name if len(active) > 1 else active[0].display_name
        return self.primary_label, self.fallback_label

    def active_slots(self) -> list[ModelSlot]:
        return [s for s in self.slots if not s.exhausted]

    def _describe_provider_backup(self, provider: str) -> str:
        slots = [s for s in self.active_slots() if s.provider == provider]
        if not slots:
            return ""
        first = slots[0].display_name
        extra = len(slots) - 1
        return f"{first} (+ {extra} modelo(s) en reserva)" if extra > 0 else first

    def describe_gemini_backup(self) -> str:
        return self._describe_provider_backup("gemini")

    def describe_openrouter_backup(self) -> str:
        return self._describe_provider_backup("openrouter")

    def describe_nvidia_backup(self) -> str:
        return self._describe_provider_backup("nvidia")

    def get_usage_summary(self) -> dict[str, Any]:
        """Devuelve métricas acumuladas de peticiones enviadas por proveedor y modelo."""
        total_sent = 0
        total_probes = 0
        total_extract_ok = 0
        total_errors = 0
        by_provider: dict[tuple[str, int], dict[str, Any]] = {}
        provider_names = {"gemini": "Gemini", "openrouter": "OpenRouter", "nvidia": "NVIDIA NIM"}

        for (provider, key_index, model), counts in self._usage_stats.items():
            sent = counts["sent"]
            probes = counts["probes"]
            extract_ok = counts["extract_ok"]
            errors = counts["errors"]
            total_sent += sent
            total_probes += probes
            total_extract_ok += extract_ok
            total_errors += errors

            group = by_provider.setdefault(
                (provider, key_index),
                {
                    "provider": provider,
                    "key_index": key_index,
                    "label": f"{provider_names.get(provider, provider)} #{key_index + 1}",
                    "sent": 0,
                    "probes": 0,
                    "extract_ok": 0,
                    "errors": 0,
                    "models": {},
                },
            )
            group["sent"] += sent
            group["probes"] += probes
            group["extract_ok"] += extract_ok
            group["errors"] += errors
            group["models"][model] = dict(counts)

        return {
            "total_sent": total_sent,
            "total_probes": total_probes,
            "total_extractions": total_sent - total_probes,
            "total_extract_ok": total_extract_ok,
            "total_errors": total_errors,
            "by_provider": list(by_provider.values()),
        }

    def print_usage_summary(self, check_openrouter_quota: bool = True) -> None:
        """Imprime el resumen de peticiones enviadas a cada proveedor/modelo (sin gastar cuota)."""
        summary = self.get_usage_summary()
        print(f"\n  ── Peticiones a APIs de IA ──────────────────────────────")
        print(
            f"  📡 Total peticiones enviadas:  {summary['total_sent']} "
            f"(inicio: {summary['total_probes']} | extracción: {summary['total_extractions']})"
        )
        print(
            f"  ✔️  Extracciones exitosas:     {summary['total_extract_ok']} "
            f"| ❌ Fallos/reintentos API: {summary['total_errors']}"
        )

        printed_or_keys: set[int] = set()
        printed_nv_keys: set[int] = set()
        for grp in summary["by_provider"]:
            extra_quota = ""
            if grp["provider"] == "openrouter" and check_openrouter_quota:
                printed_or_keys.add(grp["key_index"])
                ok_key, info_key = self._validate_openrouter_key(grp["key_index"])
                if ok_key and info_key:
                    extra_quota = f" | estado: {info_key}"
            elif grp["provider"] == "nvidia":
                printed_nv_keys.add(grp["key_index"])
            print(
                f"  • {grp['label']}: {grp['sent']} env. "
                f"(inicio: {grp['probes']}, extracción ok: {grp['extract_ok']}, errores: {grp['errors']}){extra_quota}"
            )
            for model, cnt in grp["models"].items():
                ext_sent = cnt["sent"] - cnt["probes"]
                print(
                    f"      - {model}: {cnt['sent']} env. "
                    f"(inicio: {cnt['probes']}, ext: {ext_sent}, ok: {cnt['extract_ok']}, errores: {cnt['errors']})"
                )

        if check_openrouter_quota:
            for idx in range(len(self.openrouter_keys)):
                if idx not in printed_or_keys:
                    ok_key, info_key = self._validate_openrouter_key(idx)
                    status_txt = info_key if ok_key else f"inválida ({info_key})"
                    print(f"  • OpenRouter #{idx + 1}: 0 env. (sin uso en esta corrida | {status_txt})")

        for idx in range(len(self.nvidia_keys)):
            if idx not in printed_nv_keys:
                print(f"  • NVIDIA NIM #{idx + 1}: 0 env. (sin uso en esta corrida | en reserva)")

    def _demote_slot(self, slot: ModelSlot) -> bool:
        """
        Mueve un slot crónicamente saturado al final de su bloque (proveedor, clave)
        para priorizar automáticamente los modelos que sí están respondiendo.
        """
        same_group_indices = [
            i for i, s in enumerate(self.slots)
            if s.provider == slot.provider and s.key_index == slot.key_index and not s.exhausted
        ]
        if len(same_group_indices) <= 1:
            return False
        cur_idx = self.slots.index(slot)
        last_idx = same_group_indices[-1]
        if cur_idx == last_idx:
            return False
        self.slots.pop(cur_idx)
        # Al quitar cur_idx (< last_idx), el antiguo last_idx queda en last_idx - 1;
        # insertar justo en last_idx lo coloca inmediatamente detrás de ese grupo.
        self.slots.insert(last_idx, slot)
        slot.demoted = True
        slot.consecutive_busy = 0
        return True

    def _mark_exhausted(self, slot: ModelSlot, kind: str) -> None:
        if kind == "auth_or_payment":
            for s in self.slots:
                if s.provider == slot.provider and s.key_index == slot.key_index:
                    s.exhausted = True
        elif kind == "daily_limit" and slot.provider == "openrouter" and slot.is_free_openrouter:
            for s in self.slots:
                if s.provider == "openrouter" and s.key_index == slot.key_index and s.is_free_openrouter:
                    s.exhausted = True
        else:
            slot.exhausted = True

    def _effective_cooldown_until(self, slot: ModelSlot) -> float:
        return max(slot.cooldown_until, self._provider_cooldown_until.get(slot.provider, 0.0))

    def _is_slot_cooling(self, slot: ModelSlot, now: Optional[float] = None) -> bool:
        now_ts = time.monotonic() if now is None else now
        return now_ts < self._effective_cooldown_until(slot)

    def _has_ready_alternative_provider(self, current_provider: str, now: float) -> bool:
        return any(
            s.provider != current_provider and not self._is_slot_cooling(s, now)
            for s in self.active_slots()
        )

    def _cool_provider(self, provider: str, now: float) -> float:
        strikes = getattr(self, "_provider_cooldown_strikes", None)
        if strikes is None:
            strikes = {}
            self._provider_cooldown_strikes = strikes
        count = strikes.get(provider, 0) + 1
        strikes[provider] = count
        duration = min(PROVIDER_COOLDOWN_SECONDS * (2 ** (count - 1)), 3600.0)
        self._provider_cooldown_until[provider] = now + duration
        return duration

    def _pick_next_slot(
        self,
        active: list[ModelSlot],
        failed_this_call: set[int],
        preferred_label: str = "",
        prefer_other_than: str = "",
        now: Optional[float] = None,
    ) -> ModelSlot:
        now_ts = time.monotonic() if now is None else now
        untried = [s for s in active if id(s) not in failed_this_call]
        pool = untried if untried else active
        ready = [s for s in pool if not self._is_slot_cooling(s, now_ts)]

        if prefer_other_than:
            alt_ready = [s for s in ready if s.provider != prefer_other_than]
            if alt_ready:
                ready = alt_ready

        if ready:
            if preferred_label:
                for s in ready:
                    if s.display_name == preferred_label and not s.demoted:
                        return s
            non_demoted = [s for s in ready if not s.demoted]
            return non_demoted[0] if non_demoted else ready[0]

        if prefer_other_than:
            alt_pool = [s for s in pool if s.provider != prefer_other_than]
            if alt_pool:
                pool = alt_pool
        return min(pool, key=self._effective_cooldown_until)

    def _record_success_speed(self, slot: ModelSlot, elapsed: float, now: float) -> None:
        if elapsed < SLOW_RESPONSE_SECONDS:
            slot.consecutive_busy = 0
            slot.consecutive_slow = 0
            slot.cooldown_until = 0.0
            self._provider_slow_streak[slot.provider] = 0
            strikes = getattr(self, "_provider_cooldown_strikes", None)
            if strikes is not None:
                strikes[slot.provider] = 0
            return

        slot.consecutive_busy = 0
        if not self._has_ready_alternative_provider(slot.provider, now):
            return

        slot.consecutive_slow += 1
        self._provider_slow_streak[slot.provider] = self._provider_slow_streak.get(slot.provider, 0) + 1
        if slot.consecutive_slow >= 2 or elapsed >= VERY_SLOW_RESPONSE_SECONDS:
            slot.cooldown_until = now + SLOT_COOLDOWN_SECONDS
            self._demote_slot(slot)

        if self._provider_slow_streak[slot.provider] >= 2 or elapsed >= VERY_SLOW_RESPONSE_SECONDS:
            duration = self._cool_provider(slot.provider, now)
            alt_slot = self._pick_next_slot(
                self.active_slots(), set(), prefer_other_than=slot.provider, now=now
            )
            mins = max(1, int(round(duration / 60)))
            print(
                f"\n    🐢 {slot.display_name} lento ({elapsed:.1f}s) → priorizando {alt_slot.display_name} ({mins}m)",
                end=" ",
                flush=True,
            )

    def extract_json_list(
        self,
        prompt: str,
        preferred_label: str = "",
        max_retries: int = 4,
    ) -> tuple[list[Any], bool, str]:
        """
        Envía el prompt al slot activo y parsea una lista JSON válida.
        Conmuta automáticamente entre modelos, claves y proveedores
        (Gemini -> OpenRouter -> NVIDIA NIM) si ocurre saturación, lentitud o cuota agotada.
        """
        active = self.active_slots()
        if not active:
            raise LimiteDiarioExcedidoError("Todos los proveedores, claves y modelos agotaron su cuota.")

        distinct_providers = {s.provider for s in active}
        effective_max_failures = max_retries + max(0, len(distinct_providers) - 1) * 2
        transient_failures = 0
        parse_failures = 0
        last_error = ""
        failed_this_call: set[int] = set()
        provider_busy_in_call: dict[str, int] = {}
        switch_budget = len(self.slots) * 2 + 4
        slot = self._pick_next_slot(active, failed_this_call, preferred_label=preferred_label)

        while switch_budget > 0:
            switch_budget -= 1
            active = self.active_slots()
            if not active:
                raise LimiteDiarioExcedidoError(
                    f"Cuota agotada en todos los proveedores configurados: {last_error}"
                )
            if slot not in active:
                slot = self._pick_next_slot(active, failed_this_call, preferred_label=preferred_label)

            req_start = time.monotonic()
            try:
                if slot.provider == "gemini":
                    raw = self._invoke_gemini(slot.key_index, slot.model, prompt)
                else:
                    raw = self._invoke_openai_compatible(
                        slot.provider, slot.key_index, slot.model, prompt, is_probe=False
                    )

                if not raw:
                    raise ValueError("Respuesta vacía del modelo.")

                parsed = parse_json_list(raw)
                if parsed is not None:
                    now = time.monotonic()
                    self._record_success_speed(slot, now - req_start, now)
                    return parsed, True, ""

                failed_this_call.add(id(slot))
                parse_failures += 1
                bad_label = slot.display_name
                last_error = f"Formato JSON no interpretable ({bad_label})."
                if parse_failures >= max_retries:
                    return [], False, last_error
                if len(active) > 1:
                    slot = self._pick_next_slot(active, failed_this_call)
                    print(
                        f"\n    ⚠️ JSON inválido ({bad_label}) → probando {slot.display_name}...",
                        end=" ",
                        flush=True,
                    )
                time.sleep(1.5)
                continue

            except Exception as exc:
                now = time.monotonic()
                error_msg = str(exc)
                last_error = error_msg
                failed_this_call.add(id(slot))
                kind = _classify_error(slot, exc)

                if kind in ("auth_or_payment", "daily_limit", "model_unavailable"):
                    self._mark_exhausted(slot, kind)
                    remaining = self.active_slots()
                    if not remaining:
                        raise LimiteDiarioExcedidoError(
                            f"Cuota/disponibilidad agotada en todos los proveedores ({slot.display_name}): {error_msg}"
                        )
                    reason = {
                        "auth_or_payment": "clave/crédito no disponible",
                        "daily_limit": "límite diario alcanzado",
                        "model_unavailable": "modelo no disponible",
                    }[kind]
                    next_slot = self._pick_next_slot(remaining, failed_this_call, now=now)
                    print(
                        f"\n    ⚠️ {slot.display_name} {reason} → cambiando a {next_slot.display_name}...",
                        end=" ",
                        flush=True,
                    )
                    slot = next_slot
                    time.sleep(1.5)
                    continue

                transient_failures += 1
                provider_busy_in_call[slot.provider] = provider_busy_in_call.get(slot.provider, 0) + 1
                demoted_now = False
                cooled_provider_mins = 0
                prefer_other_than = ""

                if kind == "busy":
                    slot.consecutive_busy += 1
                    self._provider_slow_streak[slot.provider] = self._provider_slow_streak.get(slot.provider, 0) + 1
                    if slot.consecutive_busy >= 2:
                        slot.cooldown_until = now + SLOT_COOLDOWN_SECONDS
                        demoted_now = self._demote_slot(slot)
                else:
                    slot.consecutive_busy = 0

                if (
                    provider_busy_in_call[slot.provider] >= 2
                    and self._has_ready_alternative_provider(slot.provider, now)
                ):
                    duration = self._cool_provider(slot.provider, now)
                    cooled_provider_mins = max(1, int(round(duration / 60)))
                    prefer_other_than = slot.provider

                updated_active = self.active_slots()
                if transient_failures >= effective_max_failures:
                    if kind == "busy":
                        print(f"\n    ⚠️ {slot.display_name} saturado", end=" ", flush=True)
                    else:
                        print(f"\n    ⚠ Error ({slot.display_name}): {_short_error(exc)}", flush=True)
                    break

                if len(updated_active) > 1:
                    next_slot = self._pick_next_slot(
                        updated_active,
                        failed_this_call,
                        prefer_other_than=prefer_other_than,
                        now=now,
                    )
                    if kind == "busy":
                        notes: list[str] = []
                        if demoted_now:
                            notes.append("relegado por saturación")
                        if cooled_provider_mins:
                            notes.append(f"proveedor {slot.provider} en pausa {cooled_provider_mins}m")
                        suffix = f" ({', '.join(notes)})" if notes else ""
                        print(
                            f"\n    ⚠️ {slot.display_name} saturado{suffix} → {next_slot.display_name}",
                            end=" ",
                            flush=True,
                        )
                    else:
                        extra_note = (
                            f" (proveedor {slot.provider} en pausa {cooled_provider_mins}m)"
                            if cooled_provider_mins
                            else ""
                        )
                        print(
                            f"\n    ⚠ Error ({slot.display_name}): {_short_error(exc)}{extra_note} → {next_slot.display_name}",
                            end=" ",
                            flush=True,
                        )
                    switched_provider = next_slot.provider != slot.provider
                    slot = next_slot
                else:
                    switched_provider = False
                    print(f"\n    ⚠ Error ({slot.display_name}): {_short_error(exc)}", flush=True)

                if switched_provider:
                    wait = 1.5
                elif kind == "busy":
                    wait = min(4 * transient_failures, 16)
                    print(f"\n    ⏳ Reintentando en {wait}s...", end=" ", flush=True)
                else:
                    wait = 2
                time.sleep(wait)

        return [], False, last_error


def init_client(
    gemini_models: Optional[list[str]] = None,
    openrouter_models: Optional[list[str]] = None,
    nvidia_models: Optional[list[str]] = None,
    inline_gemini_key: str = "",
    inline_openrouter_key: str = "",
    inline_nvidia_key: str = "",
    timeout_ms: Optional[int] = 180000,
) -> MultiProviderClient:
    """Inicializa el cliente multi-proveedor leyendo variables de entorno y respaldos."""
    gemini_keys = collect_api_keys(
        "GEMINI_API_KEY",
        extra_vars=("GEMINI_API_KEYS", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "GEMINI_API_KEY_4"),
        inline_default=inline_gemini_key,
    )
    openrouter_keys = collect_api_keys(
        "OPENROUTER_API_KEY",
        extra_vars=(
            "OPENROUTER_API_KEYS",
            "OPENROUTER_API_KEY_2",
            "OPENROUTER_API_KEY_3",
            "OPENROUTER_API_KEY_4",
        ),
        inline_default=inline_openrouter_key,
    )
    nvidia_keys = collect_api_keys(
        "NVIDIA_API_KEY",
        extra_vars=(
            "NVIDIA_API_KEYS",
            "NVIDIA_API_KEY_2",
            "NVIDIA_API_KEY_3",
            "NVIDIA_API_KEY_4",
        ),
        inline_default=inline_nvidia_key,
    )

    env_or_models = os.environ.get("OPENROUTER_MODELS", "").strip()
    custom_or_models = [m.strip() for m in env_or_models.split(",") if m.strip()] if env_or_models else None
    env_nv_models = os.environ.get("NVIDIA_MODELS", "").strip()
    custom_nv_models = [m.strip() for m in env_nv_models.split(",") if m.strip()] if env_nv_models else None
    env_provider_order = os.environ.get("PROVIDER_ORDER", "").strip()
    provider_order = _parse_provider_order(env_provider_order) if env_provider_order else DEFAULT_PROVIDER_ORDER

    if not gemini_keys and not openrouter_keys and not nvidia_keys:
        print("=" * 60)
        print("⚠  ATENCIÓN: No se detectaron claves API (GEMINI_API_KEY, OPENROUTER_API_KEY ni NVIDIA_API_KEY).")
        print("   Configura al menos una en GitHub Actions:")
        print("   (Settings > Secrets and variables > Actions)")
        print("   • GEMINI_API_KEY       (Google AI Studio)")
        print("   • OPENROUTER_API_KEY   (OpenRouter - 2da capa)")
        print("   • NVIDIA_API_KEY       (NVIDIA NIM - 3ra capa)")
        print("   O defínelas como variables de entorno antes de ejecutar.")
        print("=" * 60)
        sys.exit(1)

    return MultiProviderClient(
        gemini_keys=gemini_keys,
        openrouter_keys=openrouter_keys,
        nvidia_keys=nvidia_keys,
        gemini_models=gemini_models,
        openrouter_models=custom_or_models or openrouter_models,
        nvidia_models=custom_nv_models or nvidia_models,
        timeout_ms=timeout_ms,
        provider_order=provider_order,
    )


def select_model(client: MultiProviderClient) -> tuple[str, str]:
    """Punto de entrada compatible para seleccionar modelo primario y de respaldo."""
    return client.select_models()
