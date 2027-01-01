import base64
import json

import httpx
import pytest

from app.db.models import BotSettings
from app.scheduler import build_llm_service, uses_muse_web
from app.services.llm_provider import (
    DEFAULT_OPENCODE_MODEL,
    DEFAULT_OPENCODE_URL,
    LLMService,
    OpencodeBackend,
    parse_opencode_model_ref,
    strip_opencode_agent_banner,
)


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

    expected_auth = "Basic " + base64.b64encode(b"opencode:secret-pw").decode("ascii")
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
