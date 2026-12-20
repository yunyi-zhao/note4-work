"""只用本地模拟响应验证 Flash 请求、用量和旧设置兼容性。"""

import json

import httpx
import pytest

from app import ai_models, db, llm
from app.assistant import AssistantResult


def test_defaults_and_old_settings():
    defaults = {"assistant": "low"}
    assert set(ai_models.TASKS) == set(defaults)
    db.set_setting("ai_provider", "claude")
    db.set_setting("claude_model", "claude-haiku-5-5")
    db.set_setting("deepseek_model", "deepseek-v4-pro")
    for task, default in defaults.items():
        assert ai_models.choice(task) == ("deepseek-flash", default)
        db.set_setting(f"{task}_model", "deepseek-v4-pro")
        db.set_setting(f"{task}_effort", "xhigh")
        assert ai_models.choice(task) == ("deepseek-flash", default)
        assert "不支持" in ai_models.save(task, "deepseek-flash", "medium")
        for invalid in ("claude-sonnet-5-5", "deepseek-v4-pro"):
            with pytest.raises(ValueError):
                ai_models.save(task, invalid, "off")
        ai_models.save(task, "deepseek-flash", "off")
        assert ai_models.choice(task) == ("deepseek-flash", "off")
    with pytest.raises(ValueError):
        ai_models.save("nope", "deepseek-flash", "low")
    for t in ai_models.options():
        assert t["models"] == [{"value": "deepseek-flash", "label": "DeepSeek V4.1 Flash（1214）"}]
        assert [e["value"] for e in t["efforts"]["deepseek-flash"]] == ["off", "low", "high", "max"]


@pytest.mark.parametrize("effort", ["off", "low", "high", "max"])
def test_only_flash_with_valid_tool_choice(monkeypatch, effort):
    db.set_setting("deepseek_api_key", "ds-test")
    db.set_setting("anthropic_api_key", "other")
    db.set_setting("assistant_model", "claude-opus-5-5")
    db.set_setting("assistant_effort", effort)
    calls = []

    def handler(request):
        assert str(request.url) == "https://api.deepseek.com/anthropic/v1/messages"
        assert request.headers["x-api-key"] == "ds-test"
        body = json.loads(request.content)
        calls.append(body)
        assert body["model"] == "deepseek-flash" and "fallbacks" not in body
        if "tools" not in body:
            return httpx.Response(200, json={"content": [{"type": "text", "text": "好"}]})
        content = [{"type": "tool_use", "name": "respond", "input": {"reply": "收到"}}]
        return httpx.Response(200, json={"stop_reason": "tool_use", "content": content,
                                        "usage": {"input_tokens": 8, "output_tokens": 3}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as fake:
        monkeypatch.setattr(llm, "_http", fake)
        answer, model = llm.structured("sys", "hi", AssistantResult)
        assert answer.reply == "收到" and model == "deepseek-flash"
        assert llm.take_usage() == {"in": 8, "out": 3} and llm.take_usage() == {}
        assert llm.check_connection() == "deepseek-flash"
    call = calls[0]
    assert call["tools"][0]["name"] == "respond"
    assert "$ref" not in str(call["tools"])
    if effort == "off":
        assert call["tool_choice"] == {"type": "tool", "name": "respond"}
        assert call["thinking"] == {"type": "disabled"} and "output_config" not in call
    else:
        assert call["tool_choice"] == {"type": "auto"} and call["thinking"] == {"type": "enabled"}
        assert call["output_config"] == {"effort": effort} and call["max_tokens"] == 32_000


def test_no_fallback_after_auth_failure(monkeypatch):
    db.set_setting("deepseek_api_key", "ds-test")
    db.set_setting("anthropic_api_key", "other")
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(401)

    with httpx.Client(transport=httpx.MockTransport(handler)) as fake:
        monkeypatch.setattr(llm, "_http", fake)
        with pytest.raises(llm.LLMError, match="DeepSeek API key 无效"):
            llm.structured("s", "u", AssistantResult)
    assert calls == ["api.deepseek.com"]
