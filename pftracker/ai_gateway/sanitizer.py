"""Universal sanitization, extraction, normalization, and security auditing for LLM I/O."""
from __future__ import annotations

import json
import logging
import re

logger = logging.getLogger(__name__)

# ===========================================================================
# 1. PII and Security Regex Patterns
# ===========================================================================

# Credit / Debit Card: 13 to 19 digits with optional spaces or hyphens
CARD_PATTERN = re.compile(r"\b(?:\d{4}[ -]?\d{4}[ -]?\d{4}[ -]?\d{1,7}|\d{13,19})\b")

# Indian PAN: 5 uppercase letters, 4 digits, 1 uppercase letter
PAN_PATTERN = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]{1}\b")

# Indian Aadhaar: 12 digits, often in 4-4-4 format
AADHAAR_PATTERN = re.compile(r"\b(?:\d{4}\s\d{4}\s\d{4}|\d{4}-\d{4}-\d{4})\b")

# Indian Mobile Phone: +91 or leading 6-9, followed by 9 digits (avoid redacting mid-number UTR/refs)
PHONE_PATTERN = re.compile(r"(?<![\d+])(?:\+91[\-\s]?)?[6789]\d{9}\b")

# Bank Account Numbers: 9-18 digits preceded by common account keywords (O(N) possessive; ignores decimals like 150000000.00)
ACCOUNT_PATTERN = re.compile(
    r"(?i)\b(?:a/c|acct?|account)(?:[ \t]++no\.?)?(?:[ \t]++is|[ \t]*+:)?[ \t]*+(\d{9,18}+)(?!\.\d)(?!\d)"
)

# OTP / Passwords / PINs: 4 to 8 digits preceded by OTP keywords (O(N) possessive)
OTP_PATTERN = re.compile(
    r"(?i)\b(?:otp|one[ \t]++time[ \t]++password|pin|(?:auth|verification|secret)[ \t]++code)"
    r"(?:[ \t]++is|[ \t]*+:)?[ \t]*+(\d{4,8}+)(?!\.\d)(?!\d)"
)

# Email Addresses (strictly linear O(N): negative lookbehind prevents restarts after dots)
EMAIL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]++@(?:[A-Za-z0-9-]++\.)++[A-Za-z]{2,}\b"
)

# Secrets & API Keys (strictly linear O(N) possessive quantifiers — no overlapping backtracking)
GEMINI_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z\-_]{30,40}")
GOOGLE_OAUTH_ACCESS_PATTERN = re.compile(r"\bya29\.[0-9A-Za-z\-_.]{20,}")
GOOGLE_OAUTH_REFRESH_PATTERN = re.compile(r"(?<![A-Za-z0-9_])1//[0-9A-Za-z\-_]{20,}")
GITHUB_TOKEN_PATTERN = re.compile(
    r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)
BEARER_TOKEN_PATTERN = re.compile(r"(?i)\bbearer[ \t]++[A-Za-z0-9_\-\.=+/]{15,}")
BASIC_TOKEN_PATTERN = re.compile(r"(?i)\bbasic[ \t]++[A-Za-z0-9+/=]{12,}")
GENERIC_API_KEY_PATTERN = re.compile(r"(?i)\b(?:sk-[A-Za-z0-9_-]{20,}|shakti-[A-Za-z0-9_-]{10,})\b")
FERNET_BLOB_PATTERN = re.compile(r"\bgAAAAAB[A-Za-z0-9_\-=]{40,}\b")
JWT_PATTERN = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
URI_CRED_PATTERN = re.compile(
    r"(?i)\b((?:https?|postgres(?:ql)?|mysql|redis|rediss|amqp|mongodb(?:\+srv)?)://[^:/\s@\"']*:)(?:[^/\s@\"']+)(@)"
)
COOKIE_QUOTED_PATTERN = re.compile(r"(?i)([\"']?(?:set-)?cookie[\"']?[ \t]*+[:=][ \t]*+[\"'])([^\"']+)([\"'])")
COOKIE_HEADER_PATTERN = re.compile(r"(?i)(\b(?:set-)?cookie[ \t]*+:[ \t]*+)([^\r\n]+)")
AUTH_HEADER_PATTERN = re.compile(
    r"(?i)\b(authorization[ \t]*+[:=][ \t]*+[\"']?(?:(?:bearer|basic|token|digest)[ \t]++)?)(\[[A-Z0-9_]*REDACTED\]|[^\s\"',;}\]]+)"
)
SECRET_KV_PATTERN = re.compile(
    r'(?i)(["\']?(?:password|passwd|pwd|statement_password|portfolio_password|'
    r'token|access_token|refresh_token|refresh_token_enc|id_token|'
    r'api_key|apikey|shakti_api_key|gemini_api_key|client_secret|secret_key|'
    r'django_secret_key|expenses_encryption_key|secret|authorization|'
    r'x-api-key|x-scope-orgid|x_scope_orgid|google_credentials_json|'
    r'sessionid|session_id|csrftoken|csrf_token|private_key|code_verifier|'
    r'loki_auth_token)["\']?[ \t]*+[:=][ \t]*+["\'])([^"\']{3,})(["\'])'
)
SECRET_KV_UNQUOTED_PATTERN = re.compile(
    r"(?i)((?:^|[?&;,\s(])(?:password|passwd|pwd|statement_password|portfolio_password|"
    r"token|access_token|refresh_token|refresh_token_enc|id_token|"
    r"api_key|apikey|shakti_api_key|gemini_api_key|client_secret|secret_key|"
    r"django_secret_key|expenses_encryption_key|secret|x-api-key|x-scope-orgid|"
    r"x_scope_orgid|google_credentials_json|sessionid|session_id|"
    r"csrftoken|csrf_token|private_key|code_verifier|loki_auth_token)"
    r"[ \t]*+[:=][ \t]*+)(\[[A-Z0-9_]*REDACTED\]|[^\s&;,\"')\]}]+)"
)
QUERY_SECRET_PATTERN = re.compile(r"(?i)([?&](?:key|code|code_verifier)=)(\[[A-Z0-9_]*REDACTED\]|[^\s&\"'<>]+)")
_ALREADY_REDACTED_PATTERN = re.compile(r"^\[[A-Z0-9_]*REDACTED\]$")

# Prompt Injection Markers (strictly linear O(N) possessive whitespace quantifiers)
INJECTION_PATTERNS = [
    re.compile(r"(?i)\b(?:ignore\s++(?:all\s++)?previous\s++instructions|disregard\s++(?:all\s++)?prior\s++instructions)\b"),
    re.compile(r"(?i)\b(?:system\s*+prompt|system\s*+instruction|reveal\s++(?:your\s++)?prompt)\b"),
    re.compile(r"(?i)\b(?:you\s++are\s++now\s++in\s++developer\s++mode|dan\s++mode|jailbreak|unrestricted\s++mode)\b"),
    re.compile(r"(?i)\b(?:act\s++as\s++an\s++unfiltered|bypass\s++safety\s++filters?)\b"),
    re.compile(r"(?i)<\s*+(?:/\s*+)?(?:system|user_payload|untrusted_data|instructions)\b"),
]


# ===========================================================================
# 2. Privacy & PII Scrubbing
# ===========================================================================

def mask_pii(text: str, preserve_card_tail: bool = True) -> str:
    """Mask sensitive Personally Identifiable Information (PII) before sending to external LLMs.

    Redacts:
    - Credit/Debit cards (preserves last 4 digits by default for ledger matching)
    - Indian PAN (Permanent Account Number)
    - Indian Aadhaar
    - Indian Mobile numbers
    - Bank Account numbers
    - OTP / Verification PINs
    - Email addresses
    """
    if not text:
        return ""

    # 1. Mask Credit Cards
    def _mask_card(match: re.Match) -> str:
        s = match.group(0).replace(" ", "").replace("-", "")
        if preserve_card_tail and len(s) >= 4:
            return f"[CARD_...{s[-4:]}]"
        return "[CARD_REDACTED]"

    text = CARD_PATTERN.sub(_mask_card, text)

    # 2. Mask Bank Account Numbers
    text = ACCOUNT_PATTERN.sub(lambda m: m.group(0).replace(m.group(1), "[ACCOUNT_REDACTED]"), text)

    # 3. Mask Indian PAN
    text = PAN_PATTERN.sub("[PAN_REDACTED]", text)

    # 4. Mask Indian Aadhaar
    text = AADHAAR_PATTERN.sub("[AADHAAR_REDACTED]", text)

    # 5. Mask OTP / PIN
    text = OTP_PATTERN.sub(lambda m: m.group(0).replace(m.group(1), "[OTP_REDACTED]"), text)

    # 6. Mask Indian Mobile Phones
    text = PHONE_PATTERN.sub("[PHONE_REDACTED]", text)

    # 7. Mask Email Addresses
    text = EMAIL_PATTERN.sub("[EMAIL_REDACTED]", text)

    return text


# ===========================================================================
# 3. Prompt Injection Defense & Boundary Isolation
# ===========================================================================

def escape_xml_boundaries(text: str) -> str:
    """Escape angle brackets within untrusted user data to prevent tag breakout."""
    if not text:
        return ""
    return text.replace("<", "&lt;").replace(">", "&gt;")


def wrap_user_payload(text: str, tag: str = "user_payload", nonce: str | None = None) -> str:
    """Wrap untrusted user data in isolated XML boundary tags with tag escaping.

    Prevents prompt injection by isolating untrusted strings from system instructions.
    """
    tag_name = f"{tag}_{nonce}" if nonce else tag
    escaped = escape_xml_boundaries(text)
    return (
        f"<{tag_name}>\n"
        f"{escaped}\n"
        f"</{tag_name}>"
    )


def detect_prompt_injection(text: str) -> bool:
    """Heuristic check for common adversarial prompt injection or jailbreak patterns."""
    if not text:
        return False
    for pat in INJECTION_PATTERNS:
        if pat.search(text):
            return True
    return False


# ===========================================================================
# 4. Diagnostic Redaction for Logs and Traces
# ===========================================================================

def _redact_diag_group2(match: re.Match[str]) -> str:
    val = match.group(2).strip()
    if _ALREADY_REDACTED_PATTERN.match(val):
        return match.group(0)
    return f"{match.group(1)}[REDACTED]"


def _redact_diag_quoted_group2(match: re.Match[str]) -> str:
    val = match.group(2).strip()
    if _ALREADY_REDACTED_PATTERN.match(val):
        return match.group(0)
    return f"{match.group(1)}[REDACTED]{match.group(3)}"


def scrub_diagnostics(text: str) -> str:
    """Redact API keys, OAuth/JWT/Fernet tokens, cookies, URI creds, and secret KVs from logs and traces."""
    if not text:
        return ""
    text = GEMINI_KEY_PATTERN.sub("[GEMINI_KEY_REDACTED]", text)
    text = GOOGLE_OAUTH_ACCESS_PATTERN.sub("[OAUTH_TOKEN_REDACTED]", text)
    text = GOOGLE_OAUTH_REFRESH_PATTERN.sub("[OAUTH_REFRESH_REDACTED]", text)
    text = GITHUB_TOKEN_PATTERN.sub("[API_KEY_REDACTED]", text)
    text = BEARER_TOKEN_PATTERN.sub("Bearer [TOKEN_REDACTED]", text)
    text = BASIC_TOKEN_PATTERN.sub("Basic [TOKEN_REDACTED]", text)
    text = GENERIC_API_KEY_PATTERN.sub("[API_KEY_REDACTED]", text)
    text = FERNET_BLOB_PATTERN.sub("[FERNET_REDACTED]", text)
    text = JWT_PATTERN.sub("[JWT_REDACTED]", text)
    text = URI_CRED_PATTERN.sub(r"\1[REDACTED]\2", text)
    text = AUTH_HEADER_PATTERN.sub(_redact_diag_group2, text)
    text = COOKIE_QUOTED_PATTERN.sub(_redact_diag_quoted_group2, text)
    text = COOKIE_HEADER_PATTERN.sub(_redact_diag_group2, text)
    text = SECRET_KV_PATTERN.sub(_redact_diag_quoted_group2, text)
    text = SECRET_KV_UNQUOTED_PATTERN.sub(_redact_diag_group2, text)
    text = QUERY_SECRET_PATTERN.sub(_redact_diag_group2, text)
    return text


# Backwards compatibility alias
mask_secrets = scrub_diagnostics


# ===========================================================================
# 5. JSON Extraction & Cleaning
# ===========================================================================

def clean_json_text(text: str) -> str:
    """Extract valid JSON from LLM output, stripping reasoning tags and markdown fences.

    Handles:
    - DeepSeek reasoning traces (<think>...</think> and unclosed <think>)
    - Markdown code fences (```json, ```)
    - Preamble and postamble commentary
    - Trailing commas before closing braces or brackets
    """
    if not text:
        return ""

    # 1. Strip <think>...</think> reasoning traces if present
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    if "<think>" in text and "</think>" not in text:
        text = text.split("<think>", 1)[0]
    text = text.strip()

    # 2. Strip code block fences
    if text.startswith("```"):
        lines = text.split("\n")
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            text = "\n".join(lines[1:-1]).strip()
        else:
            text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()

    # 3. Locate outer JSON object or array
    first_obj = text.find("{")
    first_arr = text.find("[")

    if first_obj != -1 and (first_arr == -1 or first_obj < first_arr):
        # Target is a JSON object
        last_obj = text.rfind("}")
        if last_obj != -1 and last_obj > first_obj:
            text = text[first_obj:last_obj + 1].strip()
    elif first_arr != -1:
        # Target is a JSON array
        last_arr = text.rfind("]")
        if last_arr != -1 and last_arr > first_arr:
            text = text[first_arr:last_arr + 1].strip()

    # 4. Clean trailing commas before } or ]
    text = re.sub(r",\s*([\]}])", r"\1", text)
    return text


def safe_json_loads(text: str) -> tuple[dict | list | None, str]:
    """Attempt direct JSON parsing, then clean and retry.

    Returns (parsed_data, cleaned_text).
    """
    text = text.strip()
    try:
        return json.loads(text), text
    except Exception:
        cleaned = clean_json_text(text)
        try:
            return json.loads(cleaned), cleaned
        except Exception as exc:
            logger.debug("Failed to parse JSON even after sanitization: %s", exc)
            return None, cleaned
