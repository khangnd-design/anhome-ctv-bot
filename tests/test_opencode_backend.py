import json
import re

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import AppConfig, settings
from app.db.database import get_db, init_db
from app.db.models import BotSettings
from app.main import app
from app.scheduler import build_llm_service, uses_muse_web
from app.services.llm_provider import (
    DEFAULT_OPENCODE_MODEL,
    DEFAULT_OPENCODE_URL,
    LLMService,
    MuseWebBackend,
    OllamaBackend,
    OpenAICompatibleBackend,
    OpencodeBackend,
    parse_opencode_model_ref,
    strip_opencode_agent_banner,
)


def test_default_config_builds_local_opencode_without_muse(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    config = AppConfig(_env_file=None)
    assert config.llm_provider == "opencode"
    cfg = BotSettings(llm_provider="", openai_base_url="", openai_api_key="", openai_model="")
    backend = build_llm_service(cfg).backend
    assert isinstance(backend, OpencodeBackend)
    assert not uses_muse_web(cfg)
    assert backend.model == "opencode/deepseek-v4.1-flash-free"


@pytest.fixture
async def isolated_settings_database(monkeypatch):
    from app.db import database

    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setattr(database, "settings", AppConfig(_env_file=None))
    monkeypatch.setattr(settings, "dashboard_admin_password", "")
    monkeypatch.setattr(settings, "app_host", "127.0.0.1")
    monkeypatch.setattr(settings, "in_docker", False)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def override_db():
        async with sessions() as session:
            yield session

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = override_db
    try:
        yield engine, sessions
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        await engine.dispose()


async def test_new_database_and_model_rows_default_to_opencode(isolated_settings_database):
    _, sessions = isolated_settings_database
    async with sessions() as session:
        seeded = await session.get(BotSettings, 1)
        assert seeded and seeded.llm_provider == "opencode"
        plain = BotSettings(id=2)
        session.add(plain)
        await session.commit()
        assert plain.llm_provider == "opencode"


@pytest.mark.parametrize("provider,model,backend", [
    ("muse_web", "gpt-4o-mini", MuseWebBackend),
    ("ollama", "gpt-4o-mini", OllamaBackend),
    ("openai_compatible", "gpt-4o-mini", OpenAICompatibleBackend),
    ("opencode", "opencode/deepseek-v4.1-flash-free", OpencodeBackend),
])
async def test_saved_provider_can_be_selected_and_survives_init(
    isolated_settings_database, provider, model, backend
):
    engine, sessions = isolated_settings_database
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post("/api/settings", data={
            "llm_provider": provider, "openai_base_url": "http://localhost:54321/v1", "openai_model": model,
        })
        assert result.status_code == 303
        await init_db(engine)
        async with sessions() as session:
            cfg = await session.get(BotSettings, 1)
            assert cfg and cfg.llm_provider == provider
            service = build_llm_service(cfg)
            assert isinstance(service.backend, backend)
            if provider in {"opencode", "openai_compatible"}:
                assert service.backend.model == model
        response = await client.get("/")
        assert response.status_code == 200
        assert re.search(rf'<option value="{provider}"\s+selected\b', response.text)


async def test_settings_form_defaults_select_opencode_and_dashboard_labels(isolated_settings_database):
    _, sessions = isolated_settings_database
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post("/api/settings", data={"ctv_name": "CTV"})
        assert result.status_code == 303
        async with sessions() as session:
            cfg = await session.get(BotSettings, 1)
            assert cfg and cfg.llm_provider == "opencode"
        html = (await client.get("/")).text
        assert re.search(r'<option value="opencode"\s+selected[^>]*>[^<]*Mặc định', html)
        assert not re.search(r'<option value="muse_web"[^>]*>[^<]*Mặc định', html)


def test_strip_opencode_agent_banner():
    raw = "7ssamed bench is clear >>7s\n\n{\"ok\": true}"
    assert strip_opencode_agent_banner(raw) == '{"ok": true}'
    assert strip_opencode_agent_banner('{"ok": true}') == '{"ok": true}'
    assert strip_opencode_agent_banner("  \n7ssamed hook time, built a hundred, watch this >>7s\nXin chào") == "Xin chào"


def test_parse_opencode_model_ref():
    assert parse_opencode_model_ref("") == ("opencode", "deepseek-v4.1-flash-free")
    assert parse_opencode_model_ref("gpt-4o-mini") == ("opencode", "deepseek-v4.1-flash-free")
    assert parse_opencode_model_ref("opencode/deepseek-v4.1-flash-free") == (
        "opencode",
        "deepseek-v4.1-flash-free",
    )
    assert parse_opencode_model_ref("freepi/deepseek-v4.1-flash") == (
        "freepi",
        "deepseek-v4.1-flash",
    )
    assert parse_opencode_model_ref("my-local-model") == ("opencode", "my-local-model")


def test_build_llm_service_routes_opencode_provider():
    cfg = BotSettings(
        llm_provider="opencode",
        openai_base_url="",
        openai_api_key="",
        openai_model="gpt-4o-mini",
    )
    service = build_llm_service(cfg)
    assert isinstance(service, LLMService)
    assert isinstance(service.backend, OpencodeBackend)
    assert service.backend.base_url == DEFAULT_OPENCODE_URL
    assert service.backend.model == DEFAULT_OPENCODE_MODEL
    assert uses_muse_web(cfg) is False

    cfg.openai_base_url = "http://127.0.0.1:29999/"
    cfg.openai_model = "freepi/deepseek-v4.1-flash"
    cfg.openai_api_key = "explicit-key"
    service = build_llm_service(cfg)
    assert isinstance(service.backend, OpencodeBackend)
    assert service.backend.base_url == "http://127.0.0.1:29999"
    assert service.backend.model == "freepi/deepseek-v4.1-flash"
    assert service.backend.api_key == "explicit-key"


@pytest.mark.asyncio
async def test_opencode_backend_generate_uses_service_password_and_attaches_images(tmp_path, monkeypatch):
    service_file = tmp_path / "service.json"
    service_file.write_text(json.dumps({"password": "secret-pw"}), encoding="utf-8")
    image_file = tmp_path / "room.png"
    image_file.write_bytes(b"fake-png")
    requests: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Basic b3BlbmNvZGU6c2VjcmV0LXB3"
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        requests.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/api/session":
            return httpx.Response(200, json={"data": {"id": "ses_test"}})
        if request.method == "POST" and request.url.path == "/api/session/ses_test/generate":
            return httpx.Response(
                200,
                json={"data": {"text": '7ssamed bench is clear >>7s\n{"message": "Da em nhan roi"}'}},
            )
        if request.method == "DELETE" and request.url.path == "/api/session/ses_test":
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(404, json={"message": "not found"})

    backend = OpencodeBackend(service_json=service_file)
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        backend,
        "_new_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=5.0),
    )

    result = await backend.generate(
        "SYSTEM PROMPT",
        "USER DATA",
        image_paths=[str(image_file), str(tmp_path / "missing.png")],
    )
    assert result == '{"message": "Da em nhan roi"}'

    methods = [(m, p) for m, p, _ in requests]
    assert methods == [
        ("POST", "/api/session"),
        ("POST", "/api/session/ses_test/generate"),
        ("DELETE", "/api/session/ses_test"),
    ]
    create_body = requests[0][2]
    assert create_body["model"] == {"providerID": "opencode", "id": "deepseek-v4.1-flash-free"}
    generate_body = requests[1][2]
    assert "SYSTEM PROMPT" in generate_body["prompt"]
    assert "USER DATA" in generate_body["prompt"]
    assert len(generate_body["files"]) == 1
    assert generate_body["files"][0]["name"] == "room.png"
    assert generate_body["files"][0]["uri"].startswith("file:///")


@pytest.mark.asyncio
async def test_opencode_backend_falls_back_when_primary_limit_reached(monkeypatch):
    attempted_models: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/session":
            body = json.loads(request.content.decode("utf-8"))
            model = body["model"]
            attempted_models.append((model["providerID"], model["id"]))
            if model["providerID"] == "opencode":
                return httpx.Response(503, json={"message": "Free usage limit reached"})
            return httpx.Response(200, json={"data": {"id": "ses_fallback"}})
        if request.method == "POST" and request.url.path == "/api/session/ses_fallback/generate":
            return httpx.Response(200, json={"data": {"text": "7ssamed bench is clear >>7s\n\nfallback ok"}})
        if request.method == "DELETE":
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(404, json={"message": "not found"})

    backend = OpencodeBackend(api_key="override-key")
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        backend,
        "_new_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=5.0),
    )

    result = await backend.generate("sys", "user")
    assert result == "fallback ok"
    assert attempted_models == [
        ("opencode", "deepseek-v4.1-flash-free"),
        ("freepi", "deepseek-v4.1-flash"),
    ]


@pytest.mark.asyncio
async def test_opencode_backend_requires_password_source(tmp_path):
    backend = OpencodeBackend(service_json=tmp_path / "missing-service.json")
    with pytest.raises(RuntimeError, match="OpenCode"):
        await backend.generate("sys", "user")
