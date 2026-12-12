"""Hermetic tests for the local-supermemory memory provider.

No network anywhere: every test that would otherwise reach HTTP monkeypatches
``urllib.request.urlopen`` (a forbidden-urlopen stub fails the test loudly when
called). Run with a hermes-agent checkout on ``PYTHONPATH`` (core provides
``agent.memory_provider``).
"""

from __future__ import annotations

import json
import logging
import sys
import urllib.error
import urllib.request

import local_supermemory_plugin
from agent.memory_provider import MemoryProvider, RecallStatus
from local_supermemory_plugin.provider import (
    DEFAULT_BASE_URL,
    DEFAULT_CONTAINER_TAG,
    TOOL_LIST,
    TOOL_SAVE,
    TOOL_SEARCH,
    LocalSupermemoryProvider,
)


class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _forbidden_urlopen(*args, **kwargs):
    raise AssertionError("network access attempted in a hermetic test")


class _Ctx:
    """Minimal PluginContext stand-in with the memory-provider seam."""

    def __init__(self):
        self.providers = []

    def register_memory_provider(self, provider):
        self.providers.append(provider)


# -- registration ----------------------------------------------------------------


def test_register_registers_the_provider():
    ctx = _Ctx()
    local_supermemory_plugin.register(ctx)
    assert len(ctx.providers) == 1
    assert isinstance(ctx.providers[0], LocalSupermemoryProvider)
    assert ctx.providers[0].name == "local-supermemory"


def test_register_is_a_logged_no_op_without_the_core_seam(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "agent.memory_provider", None)
    monkeypatch.delitem(sys.modules, "local_supermemory_plugin.provider", raising=False)
    with caplog.at_level(logging.WARNING):
        local_supermemory_plugin.register(_Ctx())
    assert "needs a Hermes core with memory providers" in caplog.text


# -- identity / activation ---------------------------------------------------------


def test_name():
    assert LocalSupermemoryProvider().name == "local-supermemory"


def test_is_available_makes_no_network(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    provider = LocalSupermemoryProvider()
    assert provider.is_available() is True


def test_is_available_rejects_nonsense_base_url(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    monkeypatch.setenv("SUPERMEMORY_BASE_URL", "ftp://nope")
    assert LocalSupermemoryProvider().is_available() is False


def test_initialize_records_agent_context():
    provider = LocalSupermemoryProvider()
    provider.initialize("session-1", agent_context="cron", hermes_home="/tmp/x")  # noqa: S108  # fake path literal in unit test
    assert provider._session_contexts["session-1"] == "cron"


# -- tool schemas -------------------------------------------------------------------


def test_tool_schemas():
    schemas = LocalSupermemoryProvider().get_tool_schemas()
    assert [s["name"] for s in schemas] == [TOOL_SEARCH, TOOL_LIST, TOOL_SAVE]
    for schema in schemas:
        assert schema["parameters"]["type"] == "object"
        assert schema["description"]
    assert schemas[0]["parameters"]["required"] == ["query"]
    assert schemas[2]["parameters"]["required"] == ["content"]


# -- supermemory_search ---------------------------------------------------------------


def test_search_tool_success(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeResponse({"results": [{"content": "fact one"}, {"content": "fact two"}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = LocalSupermemoryProvider()
    out = json.loads(provider.handle_tool_call(TOOL_SEARCH, {"query": "facts", "limit": 2}))
    assert out == {"ok": True, "count": 2, "results": ["fact one", "fact two"]}
    assert captured["url"] == DEFAULT_BASE_URL + "/v4/search"
    assert captured["body"] == {"q": "facts", "containerTag": DEFAULT_CONTAINER_TAG, "limit": 2}
    assert captured["timeout"] == 5.0


def test_search_tool_requires_query(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    out = json.loads(LocalSupermemoryProvider().handle_tool_call(TOOL_SEARCH, {}))
    assert out["ok"] is False and "query" in out["error"]


def test_search_tool_transport_error_is_json_not_exception(monkeypatch):
    def boom(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    out = json.loads(LocalSupermemoryProvider().handle_tool_call(TOOL_SEARCH, {"query": "x"}))
    assert out["ok"] is False and "search failed" in out["error"]


def test_search_tool_http_error_is_json_not_exception(monkeypatch):
    from email.message import Message

    def boom(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 500, "boom", Message(), None)

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    out = json.loads(LocalSupermemoryProvider().handle_tool_call(TOOL_SEARCH, {"query": "x"}))
    assert out["ok"] is False


# -- supermemory_save ------------------------------------------------------------------


def test_save_tool_posts_expected_body(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse({})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = LocalSupermemoryProvider()
    provider.initialize("session-1", agent_context="primary")
    out = json.loads(provider.handle_tool_call(TOOL_SAVE, {"content": "remember this"}))
    assert out["ok"] is True and out["saved"] is True
    assert captured["url"] == DEFAULT_BASE_URL + "/v3/documents"
    assert captured["body"] == {"content": "remember this", "containerTag": DEFAULT_CONTAINER_TAG}


def test_save_tool_includes_custom_id_when_given(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse({})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = LocalSupermemoryProvider()
    provider.initialize("session-1", agent_context="primary")
    provider.handle_tool_call(TOOL_SAVE, {"content": "x", "customId": "fact-42"})
    assert captured["body"]["customId"] == "fact-42"


def test_save_tool_refused_for_non_primary_contexts(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    for context in ("cron", "subagent", "flush"):
        provider = LocalSupermemoryProvider()
        provider.initialize("session-1", agent_context=context)
        out = json.loads(provider.handle_tool_call(TOOL_SAVE, {"content": "x"}))
        assert out["ok"] is False and context in out["error"], context


def test_save_tool_allowed_without_agent_context(monkeypatch):
    """Older cores omit agent_context; writes must not break."""
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _FakeResponse({}))
    provider = LocalSupermemoryProvider()
    provider.initialize("session-1")
    out = json.loads(provider.handle_tool_call(TOOL_SAVE, {"content": "x"}))
    assert out["ok"] is True


def test_save_tool_requires_content(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    provider = LocalSupermemoryProvider()
    provider.initialize("session-1", agent_context="primary")
    out = json.loads(provider.handle_tool_call(TOOL_SAVE, {}))
    assert out["ok"] is False and "content" in out["error"]


def test_unknown_tool_returns_error_json():
    out = json.loads(LocalSupermemoryProvider().handle_tool_call("nope", {}))
    assert out["ok"] is False and "unknown tool" in out["error"]


def test_handle_tool_call_always_returns_a_string():
    result = LocalSupermemoryProvider().handle_tool_call("nope", {})
    assert isinstance(result, str)
    json.loads(result)  # must be parseable JSON


# -- configuration -----------------------------------------------------------------------


def test_env_overrides_reach_request(monkeypatch):
    from typing import Any

    captured: dict[str, Any] = {"urls": []}

    def fake_urlopen(request, timeout=None):
        captured["urls"].append(request.full_url)
        captured["headers"] = dict(request.headers)
        return _FakeResponse({"results": [{"content": "hit"}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("SUPERMEMORY_BASE_URL", "http://127.0.0.1:9999/")
    monkeypatch.setenv("SUPERMEMORY_CONTAINER_TAG", "other-tag")
    monkeypatch.setenv("SUPERMEMORY_API_KEY", "sekret")
    provider = LocalSupermemoryProvider()
    provider.handle_tool_call(TOOL_SEARCH, {"query": "x"})
    assert captured["urls"] == ["http://127.0.0.1:9999/v4/search"]
    assert captured["headers"]["Authorization"] == "Bearer sekret"
    assert captured["headers"]["Content-type"] == "application/json"


def test_search_tool_falls_back_to_v3_chunks_when_v4_empty(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        calls.append((request.full_url, body))
        if request.full_url.endswith("/v4/search"):
            return _FakeResponse({"results": []})
        return _FakeResponse(
            {"results": [{"documentId": "doc1", "chunks": [{"content": "NCA-LoRA chunk"}]}]}
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = LocalSupermemoryProvider()
    out = json.loads(provider.handle_tool_call(TOOL_SEARCH, {"query": "NCA", "limit": 3}))
    assert out == {"ok": True, "count": 1, "results": ["NCA-LoRA chunk"]}
    assert [u for u, _ in calls] == [DEFAULT_BASE_URL + "/v4/search", DEFAULT_BASE_URL + "/v3/search"]
    assert calls[1][1] == {"q": "NCA", "containerTags": [DEFAULT_CONTAINER_TAG], "limit": 3}


def test_prefetch_falls_back_to_v3_chunks_when_v4_empty(monkeypatch):
    def fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/v4/search"):
            return _FakeResponse({"results": []})
        return _FakeResponse(
            {"results": [{"documentId": "doc2", "chunks": [{"content": "Mini-AdaNCA summary"}]}]}
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = LocalSupermemoryProvider()
    block = provider.prefetch("what are my NCA research projects?")
    assert "- Mini-AdaNCA summary" in block
    status = provider.recall_status()
    assert status is not None and status.count == 1


def test_config_schema_is_env_only():
    schema = LocalSupermemoryProvider().get_config_schema()
    assert schema
    for field in schema:
        assert field.get("env_var"), f"field {field.get('key')} lacks env_var"
    # Env-only providers must NOT override save_config (contract requirement).
    assert LocalSupermemoryProvider.save_config is MemoryProvider.save_config


# -- prefetch / recall ----------------------------------------------------------------------


def test_prefetch_skips_trivial_prompts(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    provider = LocalSupermemoryProvider()
    assert provider.prefetch("hi") == ""
    assert provider.prefetch("") == ""
    assert provider.prefetch("/new") == ""
    assert provider.recall_status() is None


def test_prefetch_returns_formatted_block(monkeypatch):
    def fake_urlopen(request, timeout=None):
        return _FakeResponse({"results": [{"content": "a"}, {"content": "b"}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = LocalSupermemoryProvider()
    block = provider.prefetch("what did I decide about the deploy?")
    assert "Recalled memory" in block
    assert "- a" in block and "- b" in block
    status = provider.recall_status()
    assert isinstance(status, RecallStatus)
    assert status.count == 2


def test_prefetch_error_returns_empty_and_no_status(monkeypatch):
    def boom(request, timeout=None):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    provider = LocalSupermemoryProvider()
    assert provider.prefetch("a real question about work?") == ""
    assert provider.recall_status() is None


def test_prefetch_empty_results(monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout=None: _FakeResponse({"results": []}))
    provider = LocalSupermemoryProvider()
    assert provider.prefetch("a real question about work?") == ""
    status = provider.recall_status()
    assert status is not None and status.count == 0


# -- turn handling -----------------------------------------------------------------------------


def test_sync_turn_is_a_noop(monkeypatch):
    """No per-turn auto-capture (issue #10 non-goal): no HTTP, no state."""
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    provider = LocalSupermemoryProvider()
    provider.sync_turn("user text", "assistant text")
    provider.sync_turn("user text", "assistant text", session_id="s", messages=[], turn_author=None)


def test_system_prompt_block_mentions_both_tools():
    block = LocalSupermemoryProvider().system_prompt_block()
    assert TOOL_SEARCH in block and TOOL_LIST in block and TOOL_SAVE in block


def test_shutdown_clears_recall_state():
    provider = LocalSupermemoryProvider()
    provider.initialize("s1", agent_context="primary")
    provider._touch_store(provider._session_recalls, "s1", RecallStatus(provider_label="local-supermemory", count=1))
    provider.shutdown()
    assert provider.recall_status("s1") is None
    assert provider.recall_status() is None
# -- supermemory_list -----------------------------------------------------------------------


def test_list_tool_sorts_newest_first_and_extracts_metadata(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse({
            "memories": [
                {
                    "createdAt": "2026-12-05T10:00:00Z",
                    "customId": "drive:old",
                    "metadata": {"file_name": "older.md"},
                    "content": "old body",
                },
                {
                    "createdAt": "2026-12-07T06:14:14Z",
                    "customId": "drive:new",
                    "metadata": {"file_name": "newest.md"},
                    "content": "newest body",
                },
            ]
        })

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = LocalSupermemoryProvider()
    res = json.loads(provider.handle_tool_call(TOOL_LIST, {"limit": 5, "page": 1}))
    assert res["ok"] is True
    assert res["count"] == 2
    assert captured["url"] == f"{DEFAULT_BASE_URL}/v3/documents/list"
    assert captured["body"] == {
        "containerTags": [DEFAULT_CONTAINER_TAG],
        "limit": 5,
        "page": 1,
        "includeContent": False,
    }
    assert [i["file_name"] for i in res["items"]] == ["newest.md", "older.md"]
    assert "snippet" not in res["items"][0]


def test_list_tool_include_content_truncates_snippet(monkeypatch):
    long_text = "x" * 400
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeResponse({
            "memories": [
                {"createdAt": "2026-12-07T06:14:14Z", "customId": "doc:1", "content": long_text}
            ]
        }),
    )
    provider = LocalSupermemoryProvider()
    res = json.loads(provider.handle_tool_call(TOOL_LIST, {"include_content": True}))
    assert res["ok"] is True
    assert res["items"][0]["snippet"].endswith("...")
    assert len(res["items"][0]["snippet"]) <= 243


def test_list_tool_handles_empty_and_transport_error(monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: _FakeResponse({"memories": []})
    )
    provider = LocalSupermemoryProvider()
    empty = json.loads(provider.handle_tool_call(TOOL_LIST, {}))
    assert empty == {"ok": True, "count": 0, "page": 1, "items": []}

    def boom(request, timeout=None):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    err = json.loads(provider.handle_tool_call(TOOL_LIST, {}))
    assert err["ok"] is False
    assert "list failed" in err["error"]


def test_interleaved_sessions_isolate_write_permissions_and_recall(monkeypatch):
    def fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/v4/search"):
            body = json.loads(request.data.decode("utf-8"))
            if "primary" in body.get("q", ""):
                return _FakeResponse({"results": [{"content": "p1"}, {"content": "p2"}]})
            return _FakeResponse({"results": [{"content": "c1"}]})
        return _FakeResponse({})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = LocalSupermemoryProvider()
    provider.initialize("sess-primary", agent_context="primary")
    provider.initialize("sess-cron", agent_context="cron")

    # Concurrent cron session must not revoke primary session's write permission.
    out_primary = json.loads(
        provider.handle_tool_call(
            TOOL_SAVE, {"content": "durable fact"}, session_id="sess-primary"
        )
    )
    out_cron = json.loads(
        provider.handle_tool_call(
            TOOL_SAVE, {"content": "cron leak"}, session_id="sess-cron"
        )
    )
    assert out_primary["ok"] is True
    assert out_cron["ok"] is False and "cron" in out_cron["error"]

    # Recall status stays isolated per session across interleaved prefetch calls.
    provider.prefetch("primary question about project", session_id="sess-primary")
    provider.prefetch("cron question about schedule", session_id="sess-cron")
    s_prim = provider.recall_status("sess-primary")
    s_cron = provider.recall_status("sess-cron")
    assert s_prim is not None and s_prim.count == 2
    assert s_cron is not None and s_cron.count == 1

    # Scoped shutdown clears only the target session.
    provider.shutdown(session_id="sess-cron")
    assert provider.recall_status("sess-cron") is None
    assert provider.recall_status("sess-primary") is not None
    out_primary_after = json.loads(
        provider.handle_tool_call(
            TOOL_SAVE, {"content": "still allowed"}, session_id="sess-primary"
        )
    )
    assert out_primary_after["ok"] is True


def test_contextvars_isolate_concurrent_turns_without_explicit_session_id(monkeypatch):
    import contextvars

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda request, timeout=None: _FakeResponse({"results": [{"content": "hit"}]}),
    )
    provider = LocalSupermemoryProvider()

    ctx_primary = contextvars.copy_context()
    ctx_subagent = contextvars.copy_context()

    ctx_primary.run(provider.initialize, "ctx-primary", agent_context="primary")
    ctx_subagent.run(provider.initialize, "ctx-subagent", agent_context="subagent")

    # Even though ctx_subagent ran initialize last, ctx_primary keeps its own ContextVar.
    res_primary = ctx_primary.run(
        provider.handle_tool_call, TOOL_SAVE, {"content": "from primary"}
    )
    res_subagent = ctx_subagent.run(
        provider.handle_tool_call, TOOL_SAVE, {"content": "from subagent"}
    )
    assert json.loads(res_primary)["ok"] is True
    assert json.loads(res_subagent)["ok"] is False

    ctx_primary.run(provider.prefetch, "primary query for context")
    status_primary = ctx_primary.run(provider.recall_status)
    status_subagent = ctx_subagent.run(provider.recall_status)
    assert status_primary is not None and status_primary.count == 1
    assert status_subagent is None


def test_unknown_session_id_fails_closed_on_save(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    provider = LocalSupermemoryProvider()
    provider.initialize("known-primary", agent_context="primary")
    out = json.loads(
        provider.handle_tool_call(
            TOOL_SAVE, {"content": "should fail"}, session_id="unknown-session"
        )
    )
    assert out["ok"] is False and "unknown" in out["error"]


def test_session_store_lru_bounded():
    from local_supermemory_plugin.provider import _MAX_SESSIONS

    provider = LocalSupermemoryProvider()
    for i in range(_MAX_SESSIONS + 10):
        provider.initialize(f"sess-{i}", agent_context="primary")
    assert len(provider._session_contexts) == _MAX_SESSIONS
    assert len(provider._session_recalls) == _MAX_SESSIONS
    assert "sess-0" not in provider._session_contexts
    assert f"sess-{_MAX_SESSIONS + 9}" in provider._session_contexts

