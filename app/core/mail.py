import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import formataddr

import httpx

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)


class EmailDeliveryError(Exception):
    """Raised when an email provider request fails or is misconfigured."""


@dataclass(frozen=True, slots=True)
class EmailMessage:
    """Normalized transactional email message passed to any EmailProvider."""

    to_email: str
    subject: str
    html: str
    from_email: str
    from_name: str = ""
    to_name: str = ""
    text: str | None = None


def _sanitize_header_text(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").strip()


def format_email_address(name: str, address: str) -> str:
    clean_addr = _sanitize_header_text(address)
    if "<" in clean_addr or not name:
        return clean_addr
    return formataddr((_sanitize_header_text(name), clean_addr))


class EmailProvider(ABC):
    """Abstract base class for pluggable transactional email providers."""

    name: str

    @abstractmethod
    async def send(self, message: EmailMessage) -> str:
        """Send an email asynchronously and return the provider message ID."""

    @abstractmethod
    def send_sync(self, message: EmailMessage) -> str:
        """Send an email synchronously (for Celery workers) and return the message ID."""


class ConsoleEmailProvider(EmailProvider):
    """Development provider that logs emails instead of calling an external API."""

    name = "console"

    async def send(self, message: EmailMessage) -> str:
        recipient = format_email_address(message.to_name, message.to_email)
        logger.info(
            "Console email to %s | subject=%s", recipient, _sanitize_header_text(message.subject)
        )
        return "console-stub"

    def send_sync(self, message: EmailMessage) -> str:
        recipient = format_email_address(message.to_name, message.to_email)
        logger.info(
            "Console email to %s | subject=%s", recipient, _sanitize_header_text(message.subject)
        )
        return "console-stub"


class SenviokEmailProvider(EmailProvider):
    """Transactional email provider backed by the Senviok HTTP API (/v1/emails)."""

    name = "senviok"

    def __init__(self, *, base_url: str, api_key: str | None, timeout: float = 15.0):
        if not api_key:
            raise EmailDeliveryError(
                "MAIL_API_KEY must be configured when MAIL_PROVIDER='senviok'."
            )
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _build_payload(self, message: EmailMessage) -> dict[str, str]:
        payload: dict[str, str] = {
            "from": format_email_address(message.from_name, message.from_email),
            "to": format_email_address(message.to_name, message.to_email),
            "subject": _sanitize_header_text(message.subject),
            "html": message.html,
        }
        if message.text:
            payload["text"] = message.text
        return payload

    def _parse_response(self, resp: httpx.Response) -> str:
        if resp.status_code >= 400:
            raise EmailDeliveryError(f"Senviok API error: HTTP {resp.status_code}: {resp.text}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise EmailDeliveryError("Senviok API returned invalid JSON.") from exc
        if isinstance(body, dict):
            return str(body.get("id") or body.get("message_id") or "")
        return ""

    async def send(self, message: EmailMessage) -> str:
        payload = self._build_payload(message)
        try:
            async with httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout) as http:
                resp = await http.post("/v1/emails", json=payload, headers=self._headers())
        except httpx.HTTPError as exc:
            raise EmailDeliveryError(f"Senviok request failed: {exc}") from exc
        return self._parse_response(resp)

    def send_sync(self, message: EmailMessage) -> str:
        payload = self._build_payload(message)
        try:
            with httpx.Client(base_url=self.base_url, timeout=self.timeout) as http:
                resp = http.post("/v1/emails", json=payload, headers=self._headers())
        except httpx.HTTPError as exc:
            raise EmailDeliveryError(f"Senviok request failed: {exc}") from exc
        return self._parse_response(resp)


ProviderFactory = Callable[[Settings], EmailProvider]

_PROVIDER_FACTORIES: dict[str, ProviderFactory] = {}


def register_email_provider(name: str, factory: ProviderFactory) -> None:
    """Register an email provider factory by lowercase provider identifier."""
    _PROVIDER_FACTORIES[name.strip().lower()] = factory


def list_registered_providers() -> list[str]:
    """Return the names of all registered email providers."""
    return sorted(_PROVIDER_FACTORIES.keys())


def resolve_email_provider(settings: Settings) -> EmailProvider:
    """Instantiate the configured EmailProvider from application settings."""
    provider_name = settings.MAIL_PROVIDER.strip().lower()
    factory = _PROVIDER_FACTORIES.get(provider_name)
    if factory is None:
        supported = ", ".join(list_registered_providers())
        raise EmailDeliveryError(
            f"Unsupported MAIL_PROVIDER: '{settings.MAIL_PROVIDER}'. Supported providers: {supported}."
        )
    return factory(settings)


register_email_provider("console", lambda _settings: ConsoleEmailProvider())
register_email_provider(
    "senviok",
    lambda settings: SenviokEmailProvider(
        base_url=settings.MAIL_BASE_URL,
        api_key=settings.MAIL_API_KEY,
    ),
)


class MailClient:
    """Provider-agnostic transactional email client."""

    def __init__(self, settings: Settings, provider: EmailProvider | None = None):
        self.settings = settings
        self._provider = provider

    def _get_provider(self) -> EmailProvider:
        if self._provider is not None:
            return self._provider
        return resolve_email_provider(self.settings)

    def _build_message(
        self,
        *,
        to_email: str,
        to_name: str,
        subject: str,
        html: str,
        text: str | None = None,
    ) -> EmailMessage:
        return EmailMessage(
            to_email=to_email,
            to_name=to_name,
            subject=subject,
            html=html,
            from_email=self.settings.DEFAULT_FROM_EMAIL,
            from_name=self.settings.MAIL_FROM_NAME,
            text=text,
        )

    async def send(
        self,
        *,
        to_email: str,
        to_name: str = "",
        subject: str,
        html: str,
        text: str | None = None,
    ) -> str:
        message = self._build_message(
            to_email=to_email,
            to_name=to_name,
            subject=subject,
            html=html,
            text=text,
        )
        return await self._get_provider().send(message)

    def send_sync(
        self,
        *,
        to_email: str,
        to_name: str = "",
        subject: str,
        html: str,
        text: str | None = None,
    ) -> str:
        message = self._build_message(
            to_email=to_email,
            to_name=to_name,
            subject=subject,
            html=html,
            text=text,
        )
        return self._get_provider().send_sync(message)


mail_client = MailClient(get_settings())
