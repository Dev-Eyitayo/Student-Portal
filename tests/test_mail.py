import httpx
import pytest

from app.core.config import Settings
from app.core.mail import (
    ConsoleEmailProvider,
    EmailDeliveryError,
    EmailMessage,
    EmailProvider,
    MailClient,
    SenviokEmailProvider,
    register_email_provider,
    resolve_email_provider,
)


def _settings(**overrides) -> Settings:
    defaults = {
        "MAIL_PROVIDER": "console",
        "MAIL_BASE_URL": "https://api.senviok.live",
        "MAIL_FROM_NAME": "Olive",
        "DEFAULT_FROM_EMAIL": "noreply@kontributa.online",
        "MAIL_API_KEY": "svk_test_key",
    }
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.asyncio
async def test_console_provider_returns_stub_id():
    client = MailClient(_settings(MAIL_PROVIDER="console"))
    msg_id = await client.send(
        to_email="teacher@example.com",
        to_name="Tunde",
        subject="Welcome",
        html="<p>Hello</p>",
    )
    assert msg_id == "console-stub"
    assert isinstance(
        resolve_email_provider(_settings(MAIL_PROVIDER="console")), ConsoleEmailProvider
    )


def test_senviok_provider_requires_api_key():
    with pytest.raises(EmailDeliveryError, match="MAIL_API_KEY"):
        resolve_email_provider(_settings(MAIL_PROVIDER="senviok", MAIL_API_KEY=None))


def test_unsupported_provider_raises_clear_error():
    with pytest.raises(EmailDeliveryError, match="Unsupported MAIL_PROVIDER"):
        resolve_email_provider(_settings(MAIL_PROVIDER="unknown_provider"))


def test_register_custom_provider_and_send_sync():
    class DummyProvider(EmailProvider):
        name = "dummy"

        async def send(self, message: EmailMessage) -> str:
            return f"async:{message.to_email}"

        def send_sync(self, message: EmailMessage) -> str:
            return f"sync:{message.to_email}"

    register_email_provider("dummy", lambda _settings: DummyProvider())
    client = MailClient(_settings(MAIL_PROVIDER="dummy"))
    assert client.send_sync(to_email="parent@example.com", subject="Test", html="<p>Hi</p>") == (
        "sync:parent@example.com"
    )


@pytest.mark.asyncio
async def test_senviok_provider_payload_and_response_parsing(monkeypatch):
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(200, json={"id": "msg_senviok_123"})

    transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def mock_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_async_client)

    provider = SenviokEmailProvider(base_url="https://api.senviok.live", api_key="svk_test_123")
    client = MailClient(_settings(MAIL_PROVIDER="senviok"), provider=provider)
    msg_id = await client.send(
        to_email="ezekieleyitayo2020@gmail.com",
        to_name="Eyitayo",
        subject="Senviok Test",
        html="<p>Hello from Olive</p>",
    )
    assert msg_id == "msg_senviok_123"
    assert captured["url"] == "https://api.senviok.live/v1/emails"
    assert captured["auth"] == "Bearer svk_test_123"
    assert "noreply@kontributa.online" in captured["body"]
    assert "ezekieleyitayo2020@gmail.com" in captured["body"]
