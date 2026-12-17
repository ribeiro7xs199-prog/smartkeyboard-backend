#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SmartKeyboard AI — Backend de créditos, IA e validação de compras Google Play.

Usa SQLite local para desenvolvimento e PostgreSQL (Supabase) quando DATABASE_URL estiver definido.
A verificação de compras Google Play usa, quando disponíveis, as bibliotecas
oficiais `google-auth` e `google-api-python-client` (importadas apenas no
momento da verificação). O provedor de IA é acessado por HTTP (API compatível
com OpenAI Chat Completions).

Nunca registre em log cabeçalhos Authorization, tokens ou o texto do usuário.
Os textos gerados são apagados do banco após `result_ttl_seconds` (1 hora).

Variáveis de ambiente:
  HOST, PORT, SMARTKEYBOARD_DB, SMARTKEYBOARD_CONFIG
  AI_API_KEY, AI_API_BASE_URL, AI_MODEL, AI_PROVIDER_NAME
  GOOGLE_PLAY_SERVICE_ACCOUNT_JSON, GOOGLE_PLAY_PACKAGE_NAME
"""

import base64
import copy
import hashlib
import hmac
import json
import math
import os
import queue
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

SERVICE_NAME = "smartkeyboard-backend"
SERVICE_VERSION = "2.0.0"
PBKDF2_ITERATIONS = 210_000
MAX_BODY_BYTES = 200_000
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:\-]{8,128}$")
ALLOWED_TARGET_LANGUAGES = {"en", "es", "fr", "pt"}
LANGUAGE_NAMES = {
    "en": "inglês",
    "es": "espanhol",
    "fr": "francês",
    "pt": "português do Brasil",
}

DEFAULT_TOOLS = [
    {"id": "correct", "name": "Corrigir", "base_cost": 2, "min_cost": 2, "per_500_chars": 1},
    {"id": "improve", "name": "Melhorar escrita", "base_cost": 3, "min_cost": 2, "per_500_chars": 1},
    {"id": "rewrite", "name": "Reescrever", "base_cost": 3, "min_cost": 2, "per_500_chars": 1},
    {"id": "summarize", "name": "Resumir", "base_cost": 3, "min_cost": 2, "per_500_chars": 1},
    {"id": "continue", "name": "Continuar", "base_cost": 3, "min_cost": 2, "per_500_chars": 1},
    {"id": "translate", "name": "Traduzir", "base_cost": 3, "min_cost": 2, "per_500_chars": 1},
    {"id": "replies", "name": "Gerar respostas", "base_cost": 3, "min_cost": 2, "per_500_chars": 1},
    {"id": "tone", "name": "Ajustar tom", "base_cost": 3, "min_cost": 2, "per_500_chars": 1},
    {"id": "creative", "name": "Ideias criativas", "base_cost": 4, "min_cost": 2, "per_500_chars": 1},
]

DEFAULT_PACKAGES = [
    {"id": "starter", "product_id": "sk_credits_starter", "name": "Pacote Inicial", "credits": 100, "bonus_credits": 0, "price_cents": 990, "currency": "BRL", "recommended": False},
    {"id": "basic", "product_id": "sk_credits_basic", "name": "Pacote Básico", "credits": 300, "bonus_credits": 30, "price_cents": 2490, "currency": "BRL", "recommended": False},
    {"id": "advanced", "product_id": "sk_credits_advanced", "name": "Pacote Avançado", "credits": 700, "bonus_credits": 100, "price_cents": 4990, "currency": "BRL", "recommended": True},
    {"id": "premium", "product_id": "sk_credits_premium", "name": "Pacote Premium", "credits": 1500, "bonus_credits": 300, "price_cents": 9990, "currency": "BRL", "recommended": False},
]


# ---------------------------------------------------------------------------
# Erros
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)


class ProviderError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


class PlayVerifyError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------

def default_config():
    return {
        "welcome_credits": 30,
        "max_text_chars": 6000,
        "heartbeat_seconds": 8,
        "result_ttl_seconds": 3600,
        "allow_test_purchases": False,
        "package_name": "com.smartkeyboard.app",
        "ai": {"provider_name": "openai-compatible", "timeout_seconds": 60, "max_output_tokens": 900},
        "tools": copy.deepcopy(DEFAULT_TOOLS),
        "packages": copy.deepcopy(DEFAULT_PACKAGES),
    }


def load_config_file(path=None):
    cfg = default_config()
    candidate = path or os.environ.get("SMARTKEYBOARD_CONFIG") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "config.json"
    )
    if candidate and os.path.isfile(candidate):
        with open(candidate, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            for key, value in loaded.items():
                if key == "ai" and isinstance(value, dict):
                    merged = dict(cfg.get("ai") or {})
                    merged.update(value)
                    cfg["ai"] = merged
                else:
                    cfg[key] = value
    return cfg


# ---------------------------------------------------------------------------
# Senhas e tokens
# ---------------------------------------------------------------------------

def hash_password(password):
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(derived).decode("ascii"),
    )


def verify_password(password, stored):
    try:
        scheme, iterations, salt_b64, hash_b64 = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(hash_b64.encode("ascii"))
        derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


# Hash descartável para equalizar o tempo de resposta quando o email não existe.
_DUMMY_PASSWORD_HASH = hash_password("dummy-password-for-timing")


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def utc_iso(unix_seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(unix_seconds)))


# ---------------------------------------------------------------------------
# Provedor de IA (API compatível com OpenAI Chat Completions)
# ---------------------------------------------------------------------------

class DisabledProvider:
    configured = False
    name = ""
    model = ""

    def generate(self, tool, text, instruction, target_language):
        raise ProviderError("ai_not_configured", "A IA não está configurada no servidor.")


def build_ai_messages(tool, text, instruction, target_language):
    instruction = (instruction or "").strip()
    if tool == "correct":
        system = (
            "Você é um assistente de escrita em português do Brasil. Corrija ortografia, "
            "acentuação e gramática do texto do usuário, mantendo o sentido e o idioma originais. "
            "Responda somente com o texto corrigido, sem comentários."
        )
        user = text
    elif tool == "improve":
        system = (
            "Você é um assistente de escrita em português do Brasil. Melhore a clareza, fluidez "
            "e naturalidade do texto do usuário, mantendo o sentido. Responda somente com o texto "
            "melhorado, sem comentários."
        )
        user = (f"Instrução: {instruction}\n\n" if instruction else "") + "Texto:\n" + text
    elif tool == "rewrite":
        system = (
            "Você é um assistente de escrita em português do Brasil. Reescreva o texto do usuário "
            "com outras palavras, preservando a ideia. Responda somente com o texto reescrito, "
            "sem comentários."
        )
        user = (f"Instrução: {instruction}\n\n" if instruction else "") + "Texto:\n" + text
    elif tool == "summarize":
        system = (
            "Você é um assistente de escrita. Resuma o texto do usuário de forma objetiva, no "
            "idioma original. Responda somente com o resumo, sem comentários."
        )
        user = (f"Instrução: {instruction}\n\n" if instruction else "") + "Texto:\n" + text
    elif tool == "continue":
        system = (
            "Você é um assistente de escrita. Dê continuação ao texto do usuário, mantendo estilo "
            "e coerência, no idioma original. Responda somente com a continuação, sem repetir o "
            "texto original e sem comentários."
        )
        user = (f"Instrução: {instruction}\n\n" if instruction else "") + "Texto:\n" + text
    elif tool == "translate":
        language = LANGUAGE_NAMES.get(target_language or "en", target_language or "inglês")
        system = (
            f"Você é um tradutor profissional. Traduza o texto do usuário para {language}, "
            "preservando sentido, tom e formatação. Responda somente com a tradução, sem comentários."
        )
        user = text
    elif tool == "replies":
        system = (
            "Você sugere respostas prontas e naturais. Gere 3 respostas curtas para a mensagem "
            "do usuário, cada uma em uma linha começando com hífen, no idioma da mensagem. "
            "Considere o contexto informado, se houver. Responda somente com as opções."
        )
        user = (f"Contexto: {instruction}\n\n" if instruction else "") + "Mensagem recebida:\n" + text
    elif tool == "tone":
        tone = instruction or "neutro"
        system = (
            "Você é um assistente de escrita. Reescreva o texto do usuário no seguinte tom: "
            f"{tone}. Mantenha o sentido e o idioma originais. Responda somente com o texto "
            "reescrito, sem comentários."
        )
        user = text
    elif tool == "creative":
        system = (
            "Você é um assistente criativo. Gere conteúdo criativo, original e útil em português "
            "do Brasil a partir da solicitação do usuário. Quando fizer sentido, apresente opções "
            "numeradas. Responda somente com o conteúdo."
        )
        user = text + (f"\n\nDetalhes: {instruction}" if instruction else "")
    else:
        raise ProviderError("invalid_tool", "Ferramenta de IA desconhecida.")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


class OpenAiCompatibleProvider:
    """Cliente HTTP para /chat/completions de provedores compatíveis com OpenAI."""

    def __init__(self, api_key, base_url, model, name="openai-compatible", timeout=60.0, max_tokens=900):
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or "").strip().rstrip("/")
        self.model = (model or "").strip()
        self.name = (name or "openai-compatible").strip()
        self.timeout = float(timeout)
        self.max_tokens = int(max_tokens)

    @property
    def configured(self):
        return bool(self.api_key and self.base_url and self.model)

    def generate(self, tool, text, instruction, target_language):
        if not self.configured:
            raise ProviderError("ai_not_configured", "A IA não está configurada no servidor.")
        messages = build_ai_messages(tool, text, instruction, target_language)
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.3,
            "max_tokens": self.max_tokens,
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": "Bearer " + self.api_key,
                "User-Agent": "SmartKeyboardBackend/2.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.read(4096)
            except Exception:
                pass
            if code in (401, 403):
                raise ProviderError(
                    "ai_provider_auth_error",
                    "O provedor de IA recusou a credencial configurada no servidor. Os créditos desta ação foram estornados.",
                )
            if code == 429:
                raise ProviderError(
                    "ai_provider_rate_limited",
                    "O provedor de IA atingiu o limite de uso. Tente novamente em instantes. Os créditos desta ação foram estornados.",
                )
            raise ProviderError(
                "ai_provider_error",
                "O provedor de IA retornou um erro. Os créditos desta ação foram estornados.",
            )
        except (socket.timeout, TimeoutError):
            raise ProviderError(
                "ai_timeout",
                "O provedor de IA demorou para responder. Os créditos desta ação foram estornados.",
            )
        except urllib.error.URLError as exc:
            if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
                raise ProviderError(
                    "ai_timeout",
                    "O provedor de IA demorou para responder. Os créditos desta ação foram estornados.",
                )
            raise ProviderError(
                "ai_provider_unavailable",
                "Não foi possível conectar ao provedor de IA. Os créditos desta ação foram estornados.",
            )
        except Exception:
            raise ProviderError(
                "ai_provider_unavailable",
                "Não foi possível conectar ao provedor de IA. Os créditos desta ação foram estornados.",
            )
        try:
            obj = json.loads(raw.decode("utf-8"))
            content = obj["choices"][0]["message"]["content"]
            if isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        parts.append(part["text"])
                content = "".join(parts)
            if not isinstance(content, str):
                content = ""
        except Exception:
            raise ProviderError(
                "ai_invalid_response",
                "O provedor de IA retornou uma resposta inválida. Os créditos desta ação foram estornados.",
            )
        content = content.strip()
        if not content:
            raise ProviderError(
                "ai_empty_response",
                "O provedor de IA não retornou texto. Os créditos desta ação foram estornados.",
            )
        return content


class GeminiInteractionsProvider:
    """Cliente REST para a Gemini Interactions API (chave mantida no backend)."""

    def __init__(self, api_key, model="gemini-4-hydrogen", timeout=60.0):
        self.api_key = (api_key or "").strip()
        self.model = (model or "gemini-4-hydrogen").strip()
        self.name = "gemini-interactions"
        self.timeout = float(timeout)

    @property
    def configured(self):
        return bool(self.api_key and self.model)

    def generate(self, tool, text, instruction, target_language):
        if not self.configured:
            raise ProviderError("ai_not_configured", "Configure GEMINI_API_KEY no servidor.")

        messages = build_ai_messages(tool, text, instruction, target_language)
        system_text = messages[0]["content"]
        user_text = messages[1]["content"]
        prompt = system_text + "\n\n" + user_text
        payload = {
            "model": self.model,
            "input": prompt,
            "store": False,
        }
        request = urllib.request.Request(
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "x-goog-api-key": self.api_key,
                "User-Agent": "SmartKeyboardBackend/2.0",
            },
        )
        started_at = time.monotonic()
        raw = None
        max_attempts = 4

        for attempt in range(1, max_attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    raw = resp.read()
                    elapsed = time.monotonic() - started_at
                    sys.stderr.write(
                        f"[Gemini] HTTP {getattr(resp, 'status', 200)} | "
                        f"modelo={self.model} | tentativa={attempt}/{max_attempts} | "
                        f"duração={elapsed:.2f}s\n"
                    )
                break
            except urllib.error.HTTPError as exc:
                code = exc.code
                # Registra somente metadados; nunca registra chave, cabeçalhos ou prompt.
                error_status = ""
                error_message = ""
                try:
                    error_body = exc.read(4096)
                    error_obj = json.loads(error_body.decode("utf-8", errors="replace"))
                    error_info = error_obj.get("error", {}) if isinstance(error_obj, dict) else {}
                    if isinstance(error_info, dict):
                        error_status = str(error_info.get("status", ""))[:80]
                        error_message = str(error_info.get("message", ""))[:240]
                except Exception:
                    pass

                # 503 é indisponibilidade temporária/sobrecarga. Tenta novamente
                # com espera progressiva antes de devolver erro ao aplicativo.
                if code == 503 and attempt < max_attempts:
                    delay = min(2 ** (attempt - 1), 8)
                    elapsed = time.monotonic() - started_at
                    sys.stderr.write(
                        f"[Gemini] HTTP 503 temporário | modelo={self.model} | "
                        f"tentativa={attempt}/{max_attempts} | próxima_em={delay}s | "
                        f"status={error_status or 'indisponível'} | duração={elapsed:.2f}s\n"
                    )
                    time.sleep(delay)
                    continue

                elapsed = time.monotonic() - started_at
                sys.stderr.write(
                    f"[Gemini] HTTP {code} | modelo={self.model} | "
                    f"tentativa={attempt}/{max_attempts} | "
                    f"status={error_status or 'indisponível'} | "
                    f"detalhe={error_message or 'sem detalhe'} | duração={elapsed:.2f}s\n"
                )
                if code in (401, 403):
                    raise ProviderError("ai_provider_auth_error", "A Gemini recusou a chave configurada. Confira GEMINI_API_KEY. Os créditos foram estornados.")
                if code == 429:
                    raise ProviderError("ai_provider_rate_limited", "A Gemini atingiu o limite de uso. Tente novamente mais tarde. Os créditos foram estornados.")
                if code == 503:
                    raise ProviderError("ai_provider_unavailable", "A Gemini continua temporariamente sobrecarregada. Tente novamente em alguns instantes. Os créditos foram estornados.")
                raise ProviderError("ai_provider_error", "A Gemini retornou um erro. Os créditos foram estornados.")
            except (socket.timeout, TimeoutError):
                elapsed = time.monotonic() - started_at
                sys.stderr.write(
                    f"[Gemini] TIMEOUT | modelo={self.model} | tentativa={attempt}/{max_attempts} | "
                    f"limite={self.timeout:.0f}s | duração={elapsed:.2f}s\n"
                )
                raise ProviderError("ai_timeout", "A Gemini demorou para responder. Os créditos foram estornados.")
            except urllib.error.URLError as exc:
                elapsed = time.monotonic() - started_at
                reason = getattr(exc, "reason", None)
                reason_name = type(reason).__name__ if reason is not None else "desconhecido"
                sys.stderr.write(
                    f"[Gemini] ERRO_REDE | modelo={self.model} | "
                    f"motivo={reason_name} | duração={elapsed:.2f}s\n"
                )
                if isinstance(reason, (socket.timeout, TimeoutError)):
                    raise ProviderError("ai_timeout", "A Gemini demorou para responder. Os créditos foram estornados.")
                raise ProviderError("ai_provider_unavailable", "Não foi possível conectar à Gemini. Os créditos foram estornados.")
            except ProviderError:
                raise
            except Exception as exc:
                elapsed = time.monotonic() - started_at
                sys.stderr.write(
                    f"[Gemini] ERRO_INTERNO | modelo={self.model} | "
                    f"tipo={type(exc).__name__} | duração={elapsed:.2f}s\n"
                )
                raise ProviderError("ai_provider_unavailable", "Não foi possível conectar à Gemini. Os créditos foram estornados.")

        if raw is None:
            raise ProviderError("ai_provider_unavailable", "A Gemini não retornou uma resposta. Os créditos foram estornados.")

        try:
            obj = json.loads(raw.decode("utf-8"))
            output_text = obj.get("output_text")
            if not isinstance(output_text, str) or not output_text.strip():
                parts = []
                for step in obj.get("steps", []):
                    if isinstance(step, dict) and step.get("type") == "model_output":
                        for part in step.get("content", []):
                            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                                parts.append(part["text"])
                output_text = "\n".join(parts)
            if not isinstance(output_text, str) or not output_text.strip():
                raise ValueError("Resposta sem texto")
            return output_text.strip()
        except Exception:
            raise ProviderError("ai_invalid_response", "A Gemini retornou uma resposta vazia ou inválida. Os créditos foram estornados.")


def build_provider_from_env(config):
    ai_cfg = config.get("ai") or {}
    timeout = float(ai_cfg.get("timeout_seconds", 60))

    # Gemini tem prioridade quando GEMINI_API_KEY estiver definida.
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if gemini_key:
        gemini_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip()
        return GeminiInteractionsProvider(gemini_key, gemini_model, timeout)

    # Mantém compatibilidade com o provedor OpenAI-compatible anterior.
    api_key = os.environ.get("AI_API_KEY", "").strip()
    base_url = os.environ.get("AI_API_BASE_URL", "").strip()
    model = os.environ.get("AI_MODEL", "").strip()
    name = os.environ.get("AI_PROVIDER_NAME", "").strip() or str(ai_cfg.get("provider_name") or "openai-compatible")
    max_tokens = int(ai_cfg.get("max_output_tokens", 900))
    return OpenAiCompatibleProvider(api_key, base_url, model, name, timeout, max_tokens)


# ---------------------------------------------------------------------------
# Verificação de compras — Google Play Developer API
# ---------------------------------------------------------------------------

class PurchaseInfo:
    def __init__(self, state, acknowledged, is_test=False, order_id=None):
        self.state = int(state)
        self.acknowledged = bool(acknowledged)
        self.is_test = bool(is_test)
        self.order_id = order_id


class DisabledVerifier:
    configured = False


class PlayVerifier:
    """
    Verifica compras de produtos únicos (consumíveis) via
    androidpublisher.purchases.products.get.
    Requer `google-auth` e `google-api-python-client` instalados.
    """

    SCOPE = "https://www.googleapis.com/auth/androidpublisher"

    def __init__(self, service_account_json, package_name):
        self.service_account_json = (service_account_json or "").strip()
        self.package_name = (package_name or "").strip()
        self._service = None
        self._lock = threading.Lock()
        self._configured = None

    @property
    def configured(self):
        if self._configured is None:
            ok = bool(self.service_account_json and self.package_name)
            if ok:
                try:
                    from google.oauth2 import service_account  # noqa: F401
                    from googleapiclient.discovery import build  # noqa: F401
                except Exception:
                    ok = False
            self._configured = ok
        return self._configured

    def _get_service(self):
        with self._lock:
            if self._service is not None:
                return self._service
            from google.oauth2 import service_account
            from googleapiclient.discovery import build

            raw = self.service_account_json
            if raw.lstrip().startswith("{"):
                info = json.loads(raw)
            else:
                with open(raw, "r", encoding="utf-8") as fh:
                    info = json.load(fh)
            credentials = service_account.Credentials.from_service_account_info(info, scopes=[self.SCOPE])
            self._service = build("androidpublisher", "v3", credentials=credentials, cache_discovery=False)
            return self._service

    def verify(self, package_name, product_id, token):
        try:
            response = (
                self._get_service()
                .purchases()
                .products()
                .get(packageName=package_name, productId=product_id, token=token)
                .execute(num_retries=1)
            )
        except Exception as exc:
            status = None
            try:
                status = int(getattr(exc, "resp", {}).get("status"))
            except Exception:
                status = None
            if status in (400, 404, 410):
                raise PlayVerifyError("purchase_not_found", "Compra não encontrada no Google Play para este produto.")
            raise PlayVerifyError(
                "play_verification_failed",
                "Não foi possível verificar a compra junto ao Google Play agora. Nenhum crédito foi adicionado; tente novamente ou use \"Restaurar compras\".",
            )
        if not isinstance(response, dict):
            raise PlayVerifyError("play_verification_failed", "Resposta inválida do Google Play.")
        return PurchaseInfo(
            state=int(response.get("purchaseState", -1)),
            acknowledged=int(response.get("acknowledgementState", 0)) == 1,
            is_test=(response.get("purchaseType") == 0),
            order_id=response.get("orderId"),
        )

    def acknowledge(self, package_name, product_id, token):
        (
            self._get_service()
            .purchases()
            .products()
            .acknowledge(packageName=package_name, productId=product_id, token=token, body={})
            .execute(num_retries=1)
        )

    def consume(self, package_name, product_id, token):
        (
            self._get_service()
            .purchases()
            .products()
            .consume(packageName=package_name, productId=product_id, token=token, body={})
            .execute(num_retries=1)
        )


def build_verifier_from_env(config):
    service_account = os.environ.get("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "").strip()
    package_name = os.environ.get("GOOGLE_PLAY_PACKAGE_NAME", "").strip() or str(
        config.get("package_name") or "com.smartkeyboard.app"
    )
    return PlayVerifier(service_account, package_name)


# ---------------------------------------------------------------------------
# Banco de dados e regras de negócio
# ---------------------------------------------------------------------------

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE,
    password_hash TEXT,
    is_anonymous INTEGER NOT NULL DEFAULT 1,
    credits INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tokens_user ON tokens(user_id);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount INTEGER NOT NULL,
    balance_after INTEGER NOT NULL,
    description TEXT NOT NULL,
    ref TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id, id DESC);
CREATE TABLE IF NOT EXISTS purchases (
    purchase_token TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    order_id TEXT,
    package_name TEXT,
    credits_added INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    request_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    tool TEXT NOT NULL,
    cost INTEGER NOT NULL,
    charged INTEGER NOT NULL DEFAULT 0,
    refunded INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    result_text TEXT,
    error_code TEXT,
    error_message TEXT,
    model TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    result_expires_at INTEGER,
    UNIQUE(user_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_jobs_user_key ON jobs(user_id, idempotency_key);
"""

POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE,
    password_hash TEXT,
    is_anonymous INTEGER NOT NULL DEFAULT 1,
    credits INTEGER NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tokens_user ON tokens(user_id);
CREATE TABLE IF NOT EXISTS ledger (
    id BIGSERIAL PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount INTEGER NOT NULL,
    balance_after INTEGER NOT NULL,
    description TEXT NOT NULL,
    ref TEXT,
    created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id, id DESC);
CREATE TABLE IF NOT EXISTS purchases (
    purchase_token TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    order_id TEXT,
    package_name TEXT,
    credits_added INTEGER NOT NULL,
    created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    request_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    tool TEXT NOT NULL,
    cost INTEGER NOT NULL,
    charged INTEGER NOT NULL DEFAULT 0,
    refunded INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    result_text TEXT,
    error_code TEXT,
    error_message TEXT,
    model TEXT,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    result_expires_at BIGINT,
    UNIQUE(user_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_jobs_user_key ON jobs(user_id, idempotency_key);
"""

HISTORY_KINDS = {
    "all": None,
    "ai": ("ai_usage", "ai_refund"),
    "credits": ("welcome", "admin_credit", "ai_refund"),
    "purchases": ("purchase",),
}


class SlidingWindowLimiter:
    def __init__(self, max_events=60, window_seconds=60.0):
        self.max_events = int(max_events)
        self.window = float(window_seconds)
        self.lock = threading.Lock()
        self.events = {}

    def allow(self, key):
        now = time.monotonic()
        with self.lock:
            bucket = self.events.get(key)
            if bucket is None:
                bucket = deque()
                self.events[key] = bucket
            while bucket and now - bucket[0] > self.window:
                bucket.popleft()
            if len(bucket) >= self.max_events:
                return False
            bucket.append(now)
            return True


class PostgresConnectionAdapter:
    """Adapta chamadas SQL do backend (placeholders ?) para psycopg 3."""
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=None):
        sql = sql.replace("?", "%s")
        if params is None:
            return self.connection.execute(sql)
        return self.connection.execute(sql, params)

    def close(self):
        return self.connection.close()



class BackendApp:
    def __init__(self, config, db_path, provider=None, verifier=None,
                 result_ttl_seconds=None, heartbeat_interval=None):
        self.config = config or default_config()
        self.quiet = False
        self.welcome_credits = max(0, int(self.config.get("welcome_credits", 30)))
        self.max_text_chars = min(20000, max(100, int(self.config.get("max_text_chars", 6000))))
        self.allow_test_purchases = bool(self.config.get("allow_test_purchases", False))
        self.package_name = str(self.config.get("package_name") or "com.smartkeyboard.app")
        self.heartbeat_interval = float(
            heartbeat_interval if heartbeat_interval is not None else self.config.get("heartbeat_seconds", 8)
        )
        self.heartbeat_interval = max(0.02, self.heartbeat_interval)
        self.result_ttl_seconds = float(
            result_ttl_seconds if result_ttl_seconds is not None else self.config.get("result_ttl_seconds", 3600)
        )
        self.rate_limiter = SlidingWindowLimiter(max_events=60, window_seconds=60.0)

        self.tools = []
        for raw in (self.config.get("tools") or DEFAULT_TOOLS):
            if not isinstance(raw, dict):
                continue
            tool_id = str(raw.get("id") or "").strip()
            if not tool_id:
                continue
            self.tools.append({
                "id": tool_id,
                "name": str(raw.get("name") or tool_id),
                "base_cost": max(0, int(raw.get("base_cost", 3))),
                "min_cost": max(0, int(raw.get("min_cost", 1))),
                "per_500_chars": max(0, int(raw.get("per_500_chars", 1))),
            })
        self.tools_by_id = {t["id"]: t for t in self.tools}

        self.packages = []
        for raw in (self.config.get("packages") or DEFAULT_PACKAGES):
            if not isinstance(raw, dict):
                continue
            product_id = str(raw.get("product_id") or "").strip()
            if not product_id:
                continue
            self.packages.append({
                "id": str(raw.get("id") or product_id),
                "product_id": product_id,
                "name": str(raw.get("name") or product_id),
                "credits": max(0, int(raw.get("credits", 0))),
                "bonus_credits": max(0, int(raw.get("bonus_credits", 0))),
                "price_cents": max(0, int(raw.get("price_cents", 0))),
                "currency": str(raw.get("currency") or "BRL"),
                "recommended": bool(raw.get("recommended", False)),
            })
        self.packages_by_product = {p["product_id"]: p for p in self.packages}

        self.provider = provider if provider is not None else DisabledProvider()
        self.verifier = verifier if verifier is not None else DisabledVerifier()

        self.database_url = os.environ.get("DATABASE_URL", "").strip()
        self.db_backend = "postgresql" if self.database_url else "sqlite"
        if self.db_backend == "postgresql":
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError as exc:
                raise RuntimeError("DATABASE_URL foi definido, mas psycopg não está instalado. Instale requirements.txt.") from exc
            # Supabase exige TLS. Não sobrescreve sslmode se já estiver na URL.
            conninfo = self.database_url
            if "sslmode=" not in conninfo:
                conninfo += ("&" if "?" in conninfo else "?") + "sslmode=require"
            raw_connection = psycopg.connect(conninfo, autocommit=True, row_factory=dict_row, connect_timeout=15)
            self.conn = PostgresConnectionAdapter(raw_connection)
            schema = POSTGRES_SCHEMA
        else:
            # SQLite continua disponível para testes locais. Em produção no Render,
            # DATABASE_URL deve ser configurada para evitar perda de dados no disco efêmero.
            if os.environ.get("RENDER"):
                raise RuntimeError("Configure DATABASE_URL do Supabase no Render antes de iniciar em produção.")
            directory = os.path.dirname(os.path.abspath(db_path))
            if directory:
                os.makedirs(directory, exist_ok=True)
            self.conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None, timeout=30.0)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            schema = SQLITE_SCHEMA
        self.db_path = db_path
        self.lock = threading.RLock()
        with self.lock:
            if self.db_backend == "postgresql":
                for statement in schema.split(";"):
                    if statement.strip():
                        self.conn.execute(statement)
            else:
                self.conn.executescript(schema)

    # ---------- Propriedades de configuração ----------

    @property
    def ai_configured(self):
        return bool(getattr(self.provider, "configured", False))

    @property
    def provider_name(self):
        return str(getattr(self.provider, "name", "") or "")

    @property
    def model_name(self):
        return str(getattr(self.provider, "model", "") or "")

    @property
    def purchases_configured(self):
        return bool(getattr(self.verifier, "configured", False))

    def health(self):
        return {
            "ok": True,
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "time": int(time.time()),
            "ai_configured": self.ai_configured,
            "purchases_configured": self.purchases_configured,
            "database": self.db_backend,
        }

    def public_config(self):
        return {
            "welcome_credits": self.welcome_credits,
            "max_text_chars": self.max_text_chars,
            "tools": [dict(t) for t in self.tools],
            "packages": [
                {
                    "id": p["id"],
                    "product_id": p["product_id"],
                    "name": p["name"],
                    "credits": p["credits"],
                    "bonus_credits": p["bonus_credits"],
                    "total_credits": p["credits"] + p["bonus_credits"],
                    "price_cents": p["price_cents"],
                    "currency": p["currency"],
                    "recommended": p["recommended"],
                }
                for p in self.packages
            ],
            "ai": {
                "configured": self.ai_configured,
                "provider": self.provider_name,
                "model": self.model_name,
            },
            "purchase": {"configured": self.purchases_configured},
        }

    def close(self):
        with self.lock:
            try:
                self.conn.close()
            except Exception:
                pass

    # ---------- Transações ----------

    @contextmanager
    def _tx(self):
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                yield self.conn
            except BaseException:
                try:
                    self.conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            else:
                self.conn.execute("COMMIT")

    # ---------- Helpers de usuário/token ----------

    @staticmethod
    def user_json(row):
        return {
            "id": row["id"],
            "email": row["email"],
            "is_anonymous": bool(row["is_anonymous"]),
            "created_at": int(row["created_at"]),
            "credits": int(row["credits"]),
        }

    def _new_token(self, conn, user_id):
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        conn.execute(
            "INSERT INTO tokens(token_hash, user_id, created_at) VALUES(?,?,?)",
            (hash_token(token), user_id, now),
        )
        return token

    def authenticate_token(self, token):
        if not token:
            return None
        with self.lock:
            row = self.conn.execute(
                "SELECT u.* FROM tokens t JOIN users u ON u.id = t.user_id WHERE t.token_hash = ?",
                (hash_token(token),),
            ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def parse_bearer(auth_header):
        if not auth_header or not isinstance(auth_header, str):
            return None
        parts = auth_header.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        return token or None

    def require_user(self, auth_header):
        token = self.parse_bearer(auth_header)
        user = self.authenticate_token(token)
        if user is None:
            raise ApiError(401, "unauthorized", "Sessão inválida ou expirada. Entre novamente ou reinicie a sessão.")
        return user

    def _fresh_user(self, conn, user_id):
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row is not None else None

    # ---------- Autenticação ----------

    @staticmethod
    def _validate_new_credentials(body):
        email = body.get("email")
        password = body.get("password")
        if not isinstance(email, str) or not isinstance(password, str):
            raise ApiError(400, "invalid_request", "Informe email e senha.")
        email = email.strip().lower()
        if not email or len(email) > 254 or not EMAIL_RE.match(email):
            raise ApiError(400, "invalid_email", "Informe um email válido.")
        if len(password) < 8:
            raise ApiError(400, "weak_password", "A senha precisa ter pelo menos 8 caracteres.")
        if len(password) > 128:
            raise ApiError(400, "invalid_password", "A senha é muito longa (máximo 128 caracteres).")
        return email, password

    def _welcome_ledger(self, conn, user_id, now):
        if self.welcome_credits > 0:
            conn.execute(
                "INSERT INTO ledger(user_id, kind, amount, balance_after, description, ref, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (user_id, "welcome", self.welcome_credits, self.welcome_credits, "Bônus de boas-vindas", None, now),
            )

    def auth_anonymous(self):
        now = int(time.time())
        user_id = uuid.uuid4().hex
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO users(id, email, password_hash, is_anonymous, credits, created_at) VALUES(?,?,?,?,?,?)",
                (user_id, None, None, 1, self.welcome_credits, now),
            )
            token = self._new_token(conn, user_id)
            self._welcome_ledger(conn, user_id, now)
            user = self._fresh_user(conn, user_id)
        return {"token": token, "user": self.user_json(user)}

    def _upgrade_anonymous_tx(self, conn, user_row, email, password):
        taken = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if taken is not None:
            raise ApiError(409, "email_taken", "Este email já está cadastrado. Faça login para acessar sua conta.")
        password_hash = hash_password(password)
        conn.execute(
            "UPDATE users SET email = ?, password_hash = ?, is_anonymous = 0 WHERE id = ?",
            (email, password_hash, user_row["id"]),
        )
        conn.execute("DELETE FROM tokens WHERE user_id = ?", (user_row["id"],))
        token = self._new_token(conn, user_row["id"])
        user = self._fresh_user(conn, user_row["id"])
        return {"token": token, "user": self.user_json(user)}

    def auth_upgrade(self, user, body):
        email, password = self._validate_new_credentials(body)
        with self._tx() as conn:
            current = self._fresh_user(conn, user["id"])
            if current is None:
                raise ApiError(401, "unauthorized", "Sessão inválida ou expirada.")
            if not current["is_anonymous"]:
                raise ApiError(409, "already_registered", "Esta sessão já pertence a uma conta registrada.")
            return self._upgrade_anonymous_tx(conn, current, email, password)

    def auth_register(self, body, optional_token=None):
        email, password = self._validate_new_credentials(body)
        # Hash fora do lock para não bloquear outras requisições durante o PBKDF2.
        pre_hash = hash_password(password)
        now = int(time.time())
        with self._tx() as conn:
            if optional_token:
                row = conn.execute(
                    "SELECT u.* FROM tokens t JOIN users u ON u.id = t.user_id WHERE t.token_hash = ?",
                    (hash_token(optional_token),),
                ).fetchone()
                if row is not None and row["is_anonymous"]:
                    taken = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
                    if taken is not None:
                        raise ApiError(409, "email_taken", "Este email já está cadastrado. Faça login para acessar sua conta.")
                    conn.execute(
                        "UPDATE users SET email = ?, password_hash = ?, is_anonymous = 0 WHERE id = ?",
                        (email, pre_hash, row["id"]),
                    )
                    conn.execute("DELETE FROM tokens WHERE user_id = ?", (row["id"],))
                    token = self._new_token(conn, row["id"])
                    user = self._fresh_user(conn, row["id"])
                    return {"token": token, "user": self.user_json(user)}
            taken = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
            if taken is not None:
                raise ApiError(409, "email_taken", "Este email já está cadastrado. Faça login para acessar sua conta.")
            user_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO users(id, email, password_hash, is_anonymous, credits, created_at) VALUES(?,?,?,?,?,?)",
                (user_id, email, pre_hash, 0, self.welcome_credits, now),
            )
            token = self._new_token(conn, user_id)
            self._welcome_ledger(conn, user_id, now)
            user = self._fresh_user(conn, user_id)
        return {"token": token, "user": self.user_json(user)}

    def auth_login(self, body):
        email = body.get("email")
        password = body.get("password")
        if not isinstance(email, str) or not isinstance(password, str):
            raise ApiError(400, "invalid_request", "Informe email e senha.")
        email = email.strip().lower()
        with self.lock:
            row = self.conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        row = dict(row) if row is not None else None
        if row is None or not row.get("password_hash"):
            # Tempo semelhante ao de uma verificação real.
            verify_password(password, _DUMMY_PASSWORD_HASH)
            raise ApiError(401, "invalid_credentials", "Email ou senha incorretos.")
        if not verify_password(password, row["password_hash"]):
            raise ApiError(401, "invalid_credentials", "Email ou senha incorretos.")
        with self._tx() as conn:
            token = self._new_token(conn, row["id"])
            user = self._fresh_user(conn, row["id"])
        return {"token": token, "user": self.user_json(user)}

    def auth_logout(self, auth_header):
        token = self.parse_bearer(auth_header)
        if token:
            with self._tx() as conn:
                conn.execute("DELETE FROM tokens WHERE token_hash = ?", (hash_token(token),))
        return {"ok": True}

    def me_get(self, user):
        with self.lock:
            row = self.conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        if row is None:
            raise ApiError(401, "unauthorized", "Sessão inválida ou expirada.")
        return {"user": self.user_json(row)}

    def me_delete(self, user):
        user_id = user["id"]
        with self._tx() as conn:
            conn.execute("DELETE FROM tokens WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM ledger WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM jobs WHERE user_id = ?", (user_id,))
            # Mantém o registro do token de compra para impedir que a mesma compra
            # seja creditada novamente em outra conta (idempotência antifraude).
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return {"ok": True}

    # ---------- Histórico ----------

    def credits_history(self, user, category, limit):
        if category not in HISTORY_KINDS:
            raise ApiError(400, "invalid_category", "Categoria de histórico inválida.")
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_request", "Parâmetro limit inválido.")
        limit = max(1, min(200, limit))
        kinds = HISTORY_KINDS[category]
        with self.lock:
            if kinds is None:
                rows = self.conn.execute(
                    "SELECT * FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (user["id"], limit),
                ).fetchall()
            else:
                placeholders = ",".join("?" for _ in kinds)
                rows = self.conn.execute(
                    f"SELECT * FROM ledger WHERE user_id = ? AND kind IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                    (user["id"],) + tuple(kinds) + (limit,),
                ).fetchall()
            current = self.conn.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()
        entries = [
            {
                "id": int(r["id"]),
                "kind": r["kind"],
                "amount": int(r["amount"]),
                "balance_after": int(r["balance_after"]),
                "description": r["description"],
                "ref": r["ref"],
                "created_at": utc_iso(r["created_at"]),
                "created_unix": int(r["created_at"]),
            }
            for r in rows
        ]
        return {
            "entries": entries,
            "credits_remaining": int(current["credits"]) if current is not None else 0,
            "category": category,
        }

    # ---------- IA ----------

    def compute_cost(self, tool, text_length):
        blocks = max(1, int(math.ceil(text_length / 500.0)))
        cost = int(tool["base_cost"]) + int(tool["per_500_chars"]) * max(0, blocks - 1)
        return max(int(tool["min_cost"]), cost)

    def execute_ai(self, user, body, header_key=None):
        if not self.ai_configured:
            raise ApiError(
                503,
                "ai_not_configured",
                "A IA não está configurada no servidor. Configure GEMINI_API_KEY (e opcionalmente GEMINI_MODEL) ou as variáveis AI_API_KEY, AI_API_BASE_URL e AI_MODEL.",
            )

        tool_id = body.get("tool")
        if not isinstance(tool_id, str) or tool_id not in self.tools_by_id:
            raise ApiError(400, "invalid_tool", "Ferramenta de IA desconhecida.")
        tool = self.tools_by_id[tool_id]

        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ApiError(400, "invalid_text", "Informe um texto para a IA.")
        if len(text) > self.max_text_chars:
            raise ApiError(
                400,
                "text_too_long",
                f"O texto tem {len(text)} caracteres; o máximo permitido é {self.max_text_chars}.",
            )

        instruction = body.get("instruction")
        if instruction is not None:
            if not isinstance(instruction, str):
                raise ApiError(400, "invalid_instruction", "Instrução inválida.")
            instruction = instruction.strip()
            if len(instruction) > 1000:
                raise ApiError(400, "instruction_too_long", "A instrução é muito longa (máximo 1.000 caracteres).")
            if not instruction:
                instruction = None

        target_language = body.get("target_language")
        if target_language is not None and not isinstance(target_language, str):
            raise ApiError(400, "invalid_target_language", "Idioma de destino inválido.")
        if tool_id == "translate":
            target_language = (target_language or "").strip().lower() or "en"
            if target_language not in ALLOWED_TARGET_LANGUAGES:
                raise ApiError(400, "invalid_target_language", "Idioma de destino não suportado.")
        else:
            target_language = None

        body_key = body.get("idempotency_key")
        if body_key is not None and not isinstance(body_key, str):
            raise ApiError(400, "invalid_idempotency_key", "Chave de idempotência inválida.")
        header_key = header_key.strip() if isinstance(header_key, str) else None
        body_key = body_key.strip() if isinstance(body_key, str) else None

        key = header_key or body_key
        if header_key and body_key and header_key != body_key:
            raise ApiError(400, "idempotency_key_mismatch", "A chave de idempotência do cabeçalho e do corpo diferem.")
        if not key:
            raise ApiError(400, "missing_idempotency_key", "Informe a chave de idempotência (Idempotency-Key).")
        if not IDEMPOTENCY_RE.match(key):
            raise ApiError(400, "invalid_idempotency_key", "Chave de idempotência inválida.")

        cost = self.compute_cost(tool, len(text))
        now = int(time.time())
        user_id = user["id"]

        replay_payload = None
        stream_payload = None
        expired = False

        with self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM jobs WHERE user_id = ? AND idempotency_key = ?",
                (user_id, key),
            ).fetchone()
            if existing is not None:
                status = existing["status"]
                if status == "running":
                    raise ApiError(
                        409,
                        "request_in_progress",
                        "Já existe uma solicitação de IA em andamento para esta chave. Aguarde ou cancele.",
                    )
                if status == "completed":
                    ttl_ok = (
                        existing["result_text"] is not None
                        and existing["result_expires_at"] is not None
                        and int(existing["result_expires_at"]) > now
                    )
                    if ttl_ok:
                        fresh = self._fresh_user(conn, user_id) or user
                        credits_now = int(fresh["credits"])
                        replay_payload = [
                            {
                                "type": "started",
                                "request_id": existing["request_id"],
                                "cost": int(existing["cost"]),
                                "credits_remaining": credits_now,
                                "replayed": True,
                            },
                            {
                                "type": "result",
                                "request_id": existing["request_id"],
                                "result": existing["result_text"],
                                "cost": int(existing["cost"]),
                                "charged": int(existing["charged"]),
                                "refunded": 0,
                                "credits_remaining": credits_now,
                                "model": existing["model"],
                                "replayed": True,
                            },
                        ]
                    else:
                        conn.execute(
                            "UPDATE jobs SET result_text = NULL WHERE request_id = ?",
                            (existing["request_id"],),
                        )
                        expired = True
                else:
                    raise ApiError(
                        409,
                        "idempotency_key_used",
                        "Esta chave de idempotência já foi usada em uma solicitação cancelada ou com falha. Gere uma nova solicitação.",
                    )
            else:
                fresh = self._fresh_user(conn, user_id)
                if fresh is None:
                    raise ApiError(401, "unauthorized", "Sessão inválida ou expirada.")
                credits_now = int(fresh["credits"])
                if credits_now < cost:
                    raise ApiError(
                        402,
                        "insufficient_credits",
                        f"Créditos insuficientes: esta ação custa {cost} crédito(s) e seu saldo é {credits_now}. Escolha um pacote na Loja para continuar.",
                    )
                request_id = uuid.uuid4().hex
                credits_after = credits_now - cost
                conn.execute("UPDATE users SET credits = ? WHERE id = ?", (credits_after, user_id))
                conn.execute(
                    "INSERT INTO ledger(user_id, kind, amount, balance_after, description, ref, created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (user_id, "ai_usage", -cost, credits_after, "Assistente de IA · " + tool["name"], request_id, now),
                )
                conn.execute(
                    "INSERT INTO jobs(request_id, user_id, idempotency_key, tool, cost, charged, refunded, status, "
                    "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (request_id, user_id, key, tool_id, cost, cost, 0, "running", now, now),
                )
                stream_payload = {
                    "mode": "stream",
                    "request_id": request_id,
                    "user_id": user_id,
                    "tool": tool_id,
                    "text": text,
                    "instruction": instruction,
                    "target_language": target_language,
                    "cost": cost,
                    "started_event": {
                        "type": "started",
                        "request_id": request_id,
                        "cost": cost,
                        "credits_remaining": credits_after,
                        "replayed": False,
                    },
                }

        if expired:
            raise ApiError(
                409,
                "idempotency_expired",
                "A resposta desta solicitação expirou (limite de armazenamento de 1 hora). Gere uma nova solicitação.",
            )
        if replay_payload is not None:
            return {"mode": "replay", "events": replay_payload}
        return stream_payload

    def _job_status(self, request_id):
        with self.lock:
            row = self.conn.execute("SELECT status FROM jobs WHERE request_id = ?", (request_id,)).fetchone()
        return row["status"] if row is not None else None

    def _complete_ai_job(self, request_id, result_text):
        now = int(time.time())
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE request_id = ?", (request_id,)).fetchone()
            if row is None or row["status"] != "running":
                return None
            expires_at = int(time.time() + self.result_ttl_seconds)
            conn.execute(
                "UPDATE jobs SET status = 'completed', result_text = ?, model = ?, updated_at = ?, "
                "result_expires_at = ?, charged = cost, refunded = 0 WHERE request_id = ? AND status = 'running'",
                (result_text, self.model_name or None, now, expires_at, request_id),
            )
            fresh = self._fresh_user(conn, row["user_id"])
            credits_now = int(fresh["credits"]) if fresh is not None else 0
            return {
                "result": result_text,
                "cost": int(row["cost"]),
                "charged": int(row["cost"]),
                "credits_remaining": credits_now,
                "model": self.model_name or None,
            }

    def _fail_ai_job(self, request_id, code, message):
        now = int(time.time())
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE request_id = ?", (request_id,)).fetchone()
            if row is None or row["status"] != "running":
                return None
            cost = int(row["cost"])
            user_id = row["user_id"]
            fresh = self._fresh_user(conn, user_id)
            credits_now = int(fresh["credits"]) if fresh is not None else 0
            new_balance = credits_now + cost
            conn.execute(
                "UPDATE jobs SET status = 'failed', error_code = ?, error_message = ?, charged = 0, "
                "refunded = ?, updated_at = ? WHERE request_id = ? AND status = 'running'",
                (code, message, cost, now, request_id),
            )
            if fresh is not None:
                conn.execute("UPDATE users SET credits = ? WHERE id = ?", (new_balance, user_id))
                conn.execute(
                    "INSERT INTO ledger(user_id, kind, amount, balance_after, description, ref, created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (user_id, "ai_refund", cost, new_balance, "Estorno · falha na IA", request_id, now),
                )
            return {
                "code": code,
                "message": message,
                "refunded": cost,
                "credits_remaining": new_balance,
            }

    def _cancel_running_tx(self, conn, row):
        now = int(time.time())
        request_id = row["request_id"]
        cost = int(row["cost"])
        user_id = row["user_id"]
        fresh = self._fresh_user(conn, user_id)
        credits_now = int(fresh["credits"]) if fresh is not None else 0
        new_balance = credits_now + cost
        updated = conn.execute(
            "UPDATE jobs SET status = 'cancelled', charged = 0, refunded = ?, updated_at = ? "
            "WHERE request_id = ? AND status = 'running'",
            (cost, now, request_id),
        )
        if updated.rowcount == 0:
            return None
        if fresh is not None:
            conn.execute("UPDATE users SET credits = ? WHERE id = ?", (new_balance, user_id))
            conn.execute(
                "INSERT INTO ledger(user_id, kind, amount, balance_after, description, ref, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (user_id, "ai_refund", cost, new_balance, "Estorno · cancelamento da IA", request_id, now),
            )
        return {"status": "cancelled", "refunded": cost, "credits_remaining": new_balance, "request_id": request_id}

    def _cancel_running_by_request(self, request_id, user_id=None):
        with self._tx() as conn:
            if user_id is None:
                row = conn.execute("SELECT * FROM jobs WHERE request_id = ?", (request_id,)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE request_id = ? AND user_id = ?", (request_id, user_id)
                ).fetchone()
            if row is None or row["status"] != "running":
                return None
            return self._cancel_running_tx(conn, row)

    def cancel_ai(self, user, body):
        request_id = body.get("request_id")
        idempotency_key = body.get("idempotency_key")
        if request_id is not None and not isinstance(request_id, str):
            raise ApiError(400, "invalid_request", "request_id inválido.")
        if idempotency_key is not None and not isinstance(idempotency_key, str):
            raise ApiError(400, "invalid_request", "idempotency_key inválida.")
        request_id = request_id.strip() if isinstance(request_id, str) else None
        idempotency_key = idempotency_key.strip() if isinstance(idempotency_key, str) else None
        if not request_id and not idempotency_key:
            raise ApiError(400, "invalid_request", "Informe request_id ou idempotency_key para cancelar.")

        user_id = user["id"]
        with self._tx() as conn:
            if request_id:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE request_id = ? AND user_id = ?", (request_id, user_id)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE user_id = ? AND idempotency_key = ?", (user_id, idempotency_key)
                ).fetchone()
            fresh = self._fresh_user(conn, user_id)
            credits_now = int(fresh["credits"]) if fresh is not None else 0
            if row is None:
                return {"status": "not_found", "refunded": 0, "credits_remaining": credits_now}
            status = row["status"]
            if status == "completed":
                return {"status": "completed", "refunded": 0, "credits_remaining": credits_now, "request_id": row["request_id"]}
            if status == "failed":
                return {"status": "failed", "refunded": 0, "credits_remaining": credits_now, "request_id": row["request_id"]}
            if status == "cancelled":
                return {"status": "already_cancelled", "refunded": 0, "credits_remaining": credits_now, "request_id": row["request_id"]}
            result = self._cancel_running_tx(conn, row)
            if result is None:
                return {"status": "not_found", "refunded": 0, "credits_remaining": credits_now}
            return result

    def stream_ai(self, payload, write_line):
        """Executa o provedor em thread separada, envia heartbeats e grava o resultado/estorno."""
        request_id = payload["request_id"]
        user_id = payload["user_id"]
        tool = payload["tool"]
        text = payload["text"]
        instruction = payload.get("instruction")
        target_language = payload.get("target_language")
        started_at = time.monotonic()
        outcome_queue = queue.Queue()

        def worker():
            try:
                try:
                    output = self.provider.generate(
                        tool=tool,
                        text=text,
                        instruction=instruction,
                        target_language=target_language,
                    )
                except ProviderError as exc:
                    outcome_queue.put(("failed", self._fail_ai_job(request_id, exc.code, exc.message)))
                    return
                if not isinstance(output, str) or not output.strip():
                    msg = "O provedor de IA não retornou texto. Os créditos desta ação foram estornados."
                    outcome_queue.put(("failed", self._fail_ai_job(request_id, "ai_empty_response", msg)))
                    return
                outcome_queue.put(("done", self._complete_ai_job(request_id, output.strip())))
            except Exception:
                try:
                    msg = "Falha inesperada ao gerar a resposta. Os créditos desta ação foram estornados."
                    outcome_queue.put(("failed", self._fail_ai_job(request_id, "ai_error", msg)))
                except Exception:
                    outcome_queue.put(("failed", None))

        threading.Thread(target=worker, name="ai-" + request_id[:8], daemon=True).start()

        try:
            write_line(payload["started_event"])
        except Exception:
            # Cliente desconectou antes de receber o início: estorna e encerra.
            self._cancel_running_by_request(request_id, user_id)
            return

        while True:
            try:
                kind, outcome = outcome_queue.get(timeout=self.heartbeat_interval)
            except queue.Empty:
                if self._job_status(request_id) == "cancelled":
                    return
                elapsed_ms = int((time.monotonic() - started_at) * 1000)
                try:
                    write_line({"type": "heartbeat", "elapsed_ms": elapsed_ms})
                except Exception:
                    self._cancel_running_by_request(request_id, user_id)
                    return
                continue
            if kind == "done":
                if outcome is None:
                    # A solicitação foi cancelada enquanto o provedor respondia.
                    return
                event = {
                    "type": "result",
                    "request_id": request_id,
                    "result": outcome["result"],
                    "cost": outcome["cost"],
                    "charged": outcome["charged"],
                    "refunded": 0,
                    "credits_remaining": outcome["credits_remaining"],
                    "model": outcome["model"],
                    "replayed": False,
                }
                try:
                    write_line(event)
                except Exception:
                    pass
                return
            # kind == "failed"
            if outcome is None:
                return
            event = {
                "type": "error",
                "code": outcome["code"],
                "message": outcome["message"],
                "refunded": outcome["refunded"],
                "credits_remaining": outcome["credits_remaining"],
            }
            try:
                write_line(event)
            except Exception:
                pass
            return

    # ---------- Compras Google Play ----------

    def _ack_and_consume(self, package_name, product_id, token, info):
        if not info.acknowledged:
            try:
                self.verifier.acknowledge(package_name, product_id, token)
            except Exception:
                pass
        # Produtos consumíveis precisam ser consumidos para permitir nova compra.
        try:
            if hasattr(self.verifier, "consume"):
                self.verifier.consume(package_name, product_id, token)
        except Exception:
            pass

    def verify_purchase(self, user, body):
        if not self.purchases_configured:
            raise ApiError(
                503,
                "purchases_not_configured",
                "As compras ainda não estão configuradas no servidor (conta de serviço do Google Play).",
            )
        product_id = body.get("product_id")
        token = body.get("purchase_token")
        if not isinstance(product_id, str) or not product_id.strip():
            raise ApiError(400, "invalid_request", "Informe product_id.")
        if not isinstance(token, str) or not token.strip():
            raise ApiError(400, "invalid_request", "Informe purchase_token.")
        product_id = product_id.strip()
        token = token.strip()
        if len(token) > 4096:
            raise ApiError(400, "invalid_request", "purchase_token inválido.")

        package_name_in = body.get("package_name")
        if package_name_in is not None:
            if not isinstance(package_name_in, str):
                raise ApiError(400, "invalid_request", "package_name inválido.")
            if package_name_in.strip() and package_name_in.strip() != self.package_name:
                raise ApiError(400, "package_mismatch", "Pacote do aplicativo não corresponde ao configurado no servidor.")

        pkg = self.packages_by_product.get(product_id)
        if pkg is None:
            raise ApiError(400, "unknown_product", "Produto desconhecido. Verifique o pacote escolhido.")

        try:
            info = self.verifier.verify(self.package_name, product_id, token)
        except PlayVerifyError as exc:
            status = 409 if exc.code in ("purchase_not_found", "product_mismatch") else 502
            raise ApiError(status, exc.code, exc.message)
        except Exception:
            raise ApiError(
                502,
                "play_verification_failed",
                "Não foi possível verificar a compra junto ao Google Play agora. Nenhum crédito foi adicionado; tente novamente ou use \"Restaurar compras\".",
            )
        if info is None:
            raise ApiError(
                502,
                "play_verification_failed",
                "Não foi possível verificar a compra junto ao Google Play agora. Nenhum crédito foi adicionado; tente novamente ou use \"Restaurar compras\".",
            )
        if getattr(info, "is_test", False) and not self.allow_test_purchases:
            raise ApiError(409, "test_purchase_not_allowed", "Compras de teste do Google Play não são aceitas por este servidor.")
        if int(info.state) == 2:
            raise ApiError(409, "purchase_pending", "O pagamento ainda está pendente no Google Play. Aguarde a confirmação e use \"Restaurar compras\" depois.")
        if int(info.state) != 0:
            raise ApiError(409, "purchase_not_completed", "A compra não está concluída no Google Play. Nenhum crédito foi adicionado.")

        total = int(pkg["credits"]) + int(pkg["bonus_credits"])
        now = int(time.time())
        user_id = user["id"]

        with self._tx() as conn:
            existing = conn.execute("SELECT * FROM purchases WHERE purchase_token = ?", (token,)).fetchone()
            fresh = self._fresh_user(conn, user_id)
            if fresh is None:
                raise ApiError(401, "unauthorized", "Sessão inválida ou expirada.")
            credits_now = int(fresh["credits"])
            if existing is not None:
                if existing["user_id"] != user_id:
                    raise ApiError(409, "purchase_used", "Esta compra já foi creditada em outra conta.")
                result = {
                    "status": "already_credited",
                    "credits_added": 0,
                    "credits_remaining": credits_now,
                    "product_id": product_id,
                }
            else:
                order_id = getattr(info, "order_id", None)
                ref = order_id if order_id else ("tok:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:12])
                conn.execute(
                    "INSERT INTO purchases(purchase_token, user_id, product_id, order_id, package_name, credits_added, created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (token, user_id, product_id, order_id, self.package_name, total, now),
                )
                new_balance = credits_now + total
                conn.execute("UPDATE users SET credits = ? WHERE id = ?", (new_balance, user_id))
                conn.execute(
                    "INSERT INTO ledger(user_id, kind, amount, balance_after, description, ref, created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (user_id, "purchase", total, new_balance, "Compra · " + pkg["name"], ref, now),
                )
                result = {
                    "status": "credited",
                    "credits_added": total,
                    "credits_remaining": new_balance,
                    "product_id": product_id,
                }

        # Reconhece/consome mesmo em replay idempotente para destravar compras antigas.
        self._ack_and_consume(self.package_name, product_id, token, info)
        return result


# ---------------------------------------------------------------------------
# Servidor HTTP
# ---------------------------------------------------------------------------

class BackendHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, app):
        self.app = app
        super().__init__(addr, handler)

    def handle_error(self, request, client_address):
        # Clientes que fecham a conexão durante um stream NDJSON (cancelamento,
        # tela desligada etc.) não devem poluir o log com tracebacks.
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class BackendHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SmartKeyboardBackend/" + SERVICE_VERSION
    sys_version = ""

    def log_message(self, fmt, *args):
        app = getattr(self.server, "app", None)
        if app is not None and getattr(app, "quiet", False):
            return
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_DELETE(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def do_PATCH(self):
        self._handle()

    def do_OPTIONS(self):
        self._handle()

    # ---------- utilidades ----------

    def _handle(self):
        self._headers_sent = False
        try:
            self._dispatch()
        except ApiError as exc:
            self._send_error(exc.status, exc.code, exc.message)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            if not self._headers_sent:
                try:
                    self._send_error(500, "internal_error", "Erro interno do servidor.")
                except Exception:
                    pass
            self.close_connection = True

    @property
    def app(self):
        return self.server.app

    def _send_json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self._headers_sent = True
        self.wfile.write(data)
        self.wfile.flush()

    def _send_error(self, status, code, message):
        if self._headers_sent:
            self.close_connection = True
            return
        self._send_json(status, {"error": {"code": code, "message": message}})

    def _read_json(self, required=True):
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            if required:
                raise ApiError(400, "invalid_json", "Corpo JSON ausente.")
            return {}
        try:
            length = int(length_header)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_request", "Content-Length inválido.")
        if length < 0 or length > MAX_BODY_BYTES:
            raise ApiError(400, "invalid_request", "Corpo da requisição muito grande.")
        if length == 0:
            if required:
                raise ApiError(400, "invalid_json", "Corpo JSON ausente.")
            return {}
        raw = self.rfile.read(length)
        try:
            text = raw.decode("utf-8")
            obj = json.loads(text) if text.strip() else {}
        except Exception:
            raise ApiError(400, "invalid_json", "JSON inválido no corpo da requisição.")
        if not isinstance(obj, dict):
            raise ApiError(400, "invalid_request", "O corpo da requisição deve ser um objeto JSON.")
        return obj

    def _start_ndjson(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self._headers_sent = True
        self.close_connection = True

    def _ndjson_writer(self):
        def write_line(obj):
            data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
            self.wfile.write(data)
            self.wfile.flush()
        return write_line

    # ---------- roteamento ----------

    def _dispatch(self):
        split = urlsplit(self.path)
        path = split.path.rstrip("/") or "/"
        method = self.command
        query = parse_qs(split.query, keep_blank_values=False)
        app = self.app

        if method == "POST" and (path.startswith("/v1/auth/") or path == "/v1/me/upgrade"):
            ip = self.client_address[0] if self.client_address else "unknown"
            if not app.rate_limiter.allow(ip):
                raise ApiError(429, "rate_limited", "Muitas tentativas. Aguarde alguns instantes e tente novamente.")

        # ---- públicos ----
        if method == "GET" and path == "/v1/health":
            self._send_json(200, app.health())
            return
        if method == "GET" and path == "/v1/config":
            self._send_json(200, app.public_config())
            return
        if method == "POST" and path == "/v1/auth/anonymous":
            self._read_json(required=False)
            self._send_json(201, app.auth_anonymous())
            return
        if method == "POST" and path == "/v1/auth/register":
            body = self._read_json(required=True)
            optional_token = app.parse_bearer(self.headers.get("Authorization"))
            self._send_json(201, app.auth_register(body, optional_token=optional_token))
            return
        if method == "POST" and path == "/v1/auth/login":
            body = self._read_json(required=True)
            self._send_json(200, app.auth_login(body))
            return
        if method == "POST" and path == "/v1/auth/logout":
            app.require_user(self.headers.get("Authorization"))
            self._send_json(200, app.auth_logout(self.headers.get("Authorization")))
            return

        # ---- autenticados ----
        if method == "POST" and path == "/v1/me/upgrade":
            user = app.require_user(self.headers.get("Authorization"))
            body = self._read_json(required=True)
            self._send_json(200, app.auth_upgrade(user, body))
            return
        if method == "GET" and path == "/v1/me":
            user = app.require_user(self.headers.get("Authorization"))
            self._send_json(200, app.me_get(user))
            return
        if method == "DELETE" and path == "/v1/me":
            user = app.require_user(self.headers.get("Authorization"))
            self._send_json(200, app.me_delete(user))
            return
        if method == "GET" and path == "/v1/credits/history":
            user = app.require_user(self.headers.get("Authorization"))
            category = (query.get("category") or ["all"])[0]
            limit_raw = (query.get("limit") or ["100"])[0]
            try:
                limit = int(limit_raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_request", "Parâmetro limit inválido.")
            self._send_json(200, app.credits_history(user, category, limit))
            return
        if method == "POST" and path == "/v1/ai/execute":
            user = app.require_user(self.headers.get("Authorization"))
            body = self._read_json(required=True)
            header_key = self.headers.get("Idempotency-Key")
            result = app.execute_ai(user, body, header_key=header_key)
            write_line = self._ndjson_writer()
            if result["mode"] == "replay":
                self._start_ndjson()
                for event in result["events"]:
                    write_line(event)
                return
            self._start_ndjson()
            app.stream_ai(result, write_line)
            return
        if method == "POST" and path == "/v1/ai/cancel":
            user = app.require_user(self.headers.get("Authorization"))
            body = self._read_json(required=True)
            self._send_json(200, app.cancel_ai(user, body))
            return
        if method == "POST" and path == "/v1/purchases/verify":
            user = app.require_user(self.headers.get("Authorization"))
            body = self._read_json(required=True)
            self._send_json(200, app.verify_purchase(user, body))
            return

        raise ApiError(404, "not_found", "Rota não encontrada.")


def create_server(host, port, app):
    return BackendHTTPServer((host, int(port)), BackendHandler, app)


def main():
    config = load_config_file()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    default_db = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "smartkeyboard.db")
    db_path = os.environ.get("SMARTKEYBOARD_DB", default_db)

    provider = build_provider_from_env(config)
    verifier = build_verifier_from_env(config)
    app = BackendApp(config, db_path, provider=provider, verifier=verifier)
    server = create_server(host, port, app)

    sys.stderr.write(
        "SmartKeyboard backend %s ouvindo em http://%s:%d\n" % (SERVICE_VERSION, host, server.server_address[1])
    )
    sys.stderr.write(
        "  IA configurada: %s | Compras Google Play configuradas: %s\n"
        % ("sim" if app.ai_configured else "não", "sim" if app.purchases_configured else "não")
    )
    if not app.ai_configured:
        sys.stderr.write("  Dica: defina GEMINI_API_KEY (e opcionalmente GEMINI_MODEL) ou as variáveis AI_API_KEY, AI_API_BASE_URL e AI_MODEL.\n")
    if not app.purchases_configured:
        sys.stderr.write(
            "  Dica: instale google-auth e google-api-python-client e defina GOOGLE_PLAY_SERVICE_ACCOUNT_JSON para validar compras.\n"
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()


if __name__ == "__main__":
    main()
