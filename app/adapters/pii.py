"""PII redaction via Google Cloud DLP with a deterministic local regex fallback."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.config import AppSettings

SENSITIVE_KEY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "client_secret",
        "credential",
        "credentials",
        "google_api_key",
        "passwd",
        "password",
        "private_key",
        "refresh_token",
        "secret",
        "secret_key",
        "token",
        "access_token",
    }
)

_DLP_INFO_TYPES = (
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "US_SOCIAL_SECURITY_NUMBER",
    "CREDIT_CARD_NUMBER",
    "IP_ADDRESS",
    "AUTH_TOKEN",
    "GCP_API_KEY",
)

_SECRET_PATTERN = re.compile(
    r"(?:"
    r"AIza[0-9A-Za-z_\-]{30,}"
    r"|sk-[A-Za-z0-9_\-]{16,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|Bearer\s+[A-Za-z0-9\-._~+/]+=*"
    r")"
)
_EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_SSN_PATTERN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD_CANDIDATE_PATTERN = re.compile(r"\b(?:\d[ \-]?){13,19}\b")
_PHONE_PATTERN = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.\-])?(?:\(\d{3}\)|\d{3})[\s.\-]\d{3}[\s.\-]\d{4}\b"
)
_IPV4_PATTERN = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
)


def _passes_luhn(raw_digits: str) -> bool:
    """Validate a candidate payment card number using the Luhn checksum."""
    if not (13 <= len(raw_digits) <= 19) or not raw_digits.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(raw_digits)):
        digit = int(ch)
        if idx % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


@dataclass(slots=True)
class ScrubResult:
    """Outcome of scrubbing a text string for PII and secrets."""

    text: str
    findings: list[str] = field(default_factory=list)
    backend: str = "regex"
    used_fallback: bool = False

    @property
    def modified(self) -> bool:
        """Return True if at least one PII or secret pattern was redacted."""
        return bool(self.findings)


class PiiScrubber(Protocol):
    """Protocol implemented by both Cloud DLP and local regex scrubbers."""

    def scrub_text(self, text: str) -> ScrubResult:
        """Return redacted text and detected finding categories."""

    def scrub_data(self, value: Any) -> Any:
        """Recursively redact strings and sensitive-key values inside nested data."""


class _BaseRecursiveScrubber:
    """Shared recursive sanitizer for dicts, lists, tuples, and primitive values."""

    def scrub_text(self, text: str) -> ScrubResult:
        raise NotImplementedError

    def scrub_data(self, value: Any, *, _depth: int = 0) -> Any:
        if _depth > 8:
            return "[TRUNCATED]"
        if isinstance(value, str):
            return self.scrub_text(value).text
        if isinstance(value, dict):
            sanitized: dict[str, Any] = {}
            for key, item in value.items():
                key_str = str(key)
                if key_str.strip().lower() in SENSITIVE_KEY_NAMES:
                    sanitized[key_str] = "[REDACTED:SECRET]"
                else:
                    sanitized[key_str] = self.scrub_data(item, _depth=_depth + 1)
            return sanitized
        if isinstance(value, list):
            return [self.scrub_data(item, _depth=_depth + 1) for item in value]
        if isinstance(value, tuple):
            return tuple(self.scrub_data(item, _depth=_depth + 1) for item in value)
        return value


class RegexPiiScrubber(_BaseRecursiveScrubber):
    """Deterministic local scrubber used for offline runs, tests, and DLP fallback."""

    def scrub_text(self, text: str) -> ScrubResult:
        if not text:
            return ScrubResult(text=text, backend="regex")

        findings: list[str] = []
        updated = text

        def _replace(pattern: re.Pattern[str], label: str, source: str) -> str:
            def _sub(_match: re.Match[str]) -> str:
                if label not in findings:
                    findings.append(label)
                return f"[REDACTED:{label}]"

            return pattern.sub(_sub, source)

        def _replace_cards(source: str) -> str:
            def _sub(match: re.Match[str]) -> str:
                digits = re.sub(r"\D", "", match.group(0))
                if _passes_luhn(digits):
                    if "CREDIT_CARD" not in findings:
                        findings.append("CREDIT_CARD")
                    return "[REDACTED:CREDIT_CARD]"
                return match.group(0)

            return _CARD_CANDIDATE_PATTERN.sub(_sub, source)

        updated = _replace(_SECRET_PATTERN, "SECRET", updated)
        updated = _replace(_EMAIL_PATTERN, "EMAIL", updated)
        updated = _replace(_SSN_PATTERN, "SSN", updated)
        updated = _replace_cards(updated)
        updated = _replace(_PHONE_PATTERN, "PHONE", updated)
        updated = _replace(_IPV4_PATTERN, "IP_ADDRESS", updated)
        return ScrubResult(text=updated, findings=findings, backend="regex")


class CloudDlpPiiScrubber(_BaseRecursiveScrubber):
    """Google Cloud Sensitive Data Protection (DLP) scrubber with safe regex fallback."""

    def __init__(
        self,
        project_id: str,
        *,
        location: str = "global",
        client: object | None = None,
        fallback: RegexPiiScrubber | None = None,
    ) -> None:
        if not project_id or not project_id.strip():
            raise ValueError("project_id is required when using Cloud DLP.")
        self._project_id = project_id.strip()
        self._location = location.strip() or "global"
        self._client = client
        self._fallback = fallback or RegexPiiScrubber()

    def _get_client(self):
        if self._client is None:
            from google.cloud import dlp_v2

            self._client = dlp_v2.DlpServiceClient()
        return self._client

    def scrub_text(self, text: str) -> ScrubResult:
        if not text:
            return ScrubResult(text=text, backend="cloud_dlp")

        parent = (
            f"projects/{self._project_id}/locations/{self._location}"
            if self._location != "global"
            else f"projects/{self._project_id}"
        )
        request = {
            "parent": parent,
            "inspect_config": {"info_types": [{"name": name} for name in _DLP_INFO_TYPES]},
            "deidentify_config": {
                "info_type_transformations": {
                    "transformations": [
                        {"primitive_transformation": {"replace_with_info_type_config": {}}}
                    ]
                }
            },
            "item": {"value": text},
        }
        try:
            response = self._get_client().deidentify_content(request=request)
            dlp_text = response.item.value
            findings: list[str] = []
            overview = getattr(response, "overview", None)
            for summary in getattr(overview, "transformation_summaries", ()) or ():
                info_type = getattr(getattr(summary, "info_type", None), "name", None)
                if info_type and info_type not in findings:
                    findings.append(info_type)
            # Apply local regex pass after DLP so synthetic bearer/API tokens are also caught.
            secondary = self._fallback.scrub_text(dlp_text)
            for label in secondary.findings:
                if label not in findings:
                    findings.append(label)
            return ScrubResult(text=secondary.text, findings=findings, backend="cloud_dlp")
        except Exception:
            # Fail safe: never emit unscrubbed telemetry if Cloud DLP is unreachable.
            fallback_result = self._fallback.scrub_text(text)
            return ScrubResult(
                text=fallback_result.text,
                findings=fallback_result.findings,
                backend="cloud_dlp",
                used_fallback=True,
            )


def build_pii_scrubber(settings: AppSettings) -> PiiScrubber:
    """Construct the configured PII scrubber (Cloud DLP or deterministic regex)."""
    if settings.pii_backend == "cloud_dlp":
        if not settings.google_cloud_project:
            raise ValueError("GOOGLE_CLOUD_PROJECT must be set when PII_BACKEND=cloud_dlp.")
        return CloudDlpPiiScrubber(
            project_id=settings.google_cloud_project,
            location=settings.google_cloud_location,
        )
    return RegexPiiScrubber()
