"""While a command runs longer than the prompt cache lives, the cache is read again so the next call does not have to
write the whole context a second time."""
from __future__ import annotations

import json

import pytest

from fake_providers import FakeAnthropic, text, tool_use
from fakes import FakeResponses, call, load_runtime, make_session, meta, say, transcript

PRICES = {"input": 1e-5, "cached_input": 1e-6, "cache_write": 1.25e-5, "output": 5e-5}


def claude(tmp_path, url, monkeypatch, **cfg):
    monkeypatch.setenv("FH_ANTHROPIC_KEY", "sk-ant-test")
    cfg = {"cache_keepalive_s": 0.3, **cfg}
    return make_session(tmp_path, url, provider="anthropic", api_key_env="FH_ANTHROPIC_KEY", model="claude-opus-5-5",
                        pricing_per_token=PRICES, **cfg)


def journal(h, kind):
    lines = (h / "log" / "journal.jsonl").read_text().splitlines()
    return [e for e in map(json.loads, lines) if e.get("kind") == kind]


def run(tmp_path, monkeypatch, script, **cfg):
    srv = FakeAnthropic(script)
    try:
        h = claude(tmp_path, srv.url, monkeypatch, **cfg)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    return srv, h


def same_but_for_the_reply(body):
    return {k: v for k, v in body.items() if k not in ("max_tokens", "stream")}


def test_a_long_command_keeps_the_cache_warm_with_the_last_request_and_no_reply(tmp_path, monkeypatch):
    srv, h = run(tmp_path, monkeypatch, [[tool_use("bash", 1, command="sleep 1.4; echo ready")], [text("done")]])
    assert len(srv.requests) == 2 and len(srv.keepalives) >= 2            # the script was not consumed by keep-alives
    for ping in srv.keepalives:
        # tools, thinking, effort and messages exactly as cached: any difference would write the context again
        assert same_but_for_the_reply(ping) == same_but_for_the_reply(srv.requests[0])
        assert ping["max_tokens"] == 0 and not ping.get("stream")
    m, sent = meta(h), journal(h, "cache_keepalive")
    assert m["model_calls"] == 2 and m["cache_keepalives"] == len(srv.keepalives) == len(sent)
    assert all(e["ok"] and e["hit"] and e["cached_tokens"] == 995 and e["output_tokens"] == 0 for e in sent)
    each = 5 * 1e-5 + 995 * 1e-6
    assert m["cache_keepalive_cost_usd"] == pytest.approx(len(sent) * each, rel=1e-6)
    calls = 2 * (100 * 1e-5 + 850 * 1e-6 + 50 * 1.25e-5 + 40 * 5e-5)
    assert m["cost_usd"] == pytest.approx(calls + len(sent) * each, rel=1e-6)   # the model sees what it really costs
    assert m["cached_tokens"] == 2 * 850 + len(sent) * 995
    assert "ready" in json.dumps(transcript(h))


def test_no_keepalive_for_a_short_command_or_when_turned_off(tmp_path, monkeypatch):
    srv, h = run(tmp_path, monkeypatch, [[tool_use("bash", 1, command="echo quick")], [text("done")]])
    assert srv.keepalives == [] and "cache_keepalives" not in meta(h)
    srv, h = run(tmp_path / "off", monkeypatch, [[tool_use("bash", 1, command="sleep 0.8")], [text("done")]],
                 cache_keepalive_s=0)
    assert srv.keepalives == []


def test_a_prompt_too_short_to_be_cached_is_not_refreshed_and_not_counted_as_a_miss(tmp_path, monkeypatch):
    srv = FakeAnthropic([[tool_use("bash", 1, command="sleep 0.8")], [tool_use("bash", 2, command="sleep 0.8")],
                         [text("done")]],
                        usage={"input_tokens": 900, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0})

    def grown(_body):                         # the second request is long enough: from here on there is a cache
        srv.usage = {"input_tokens": 100, "cache_creation_input_tokens": 4000, "cache_read_input_tokens": 0}
        return [tool_use("bash", 2, command="sleep 0.8")]
    srv.script[1] = grown
    try:
        h = claude(tmp_path, srv.url, monkeypatch)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    sent = journal(h, "cache_keepalive")
    assert len(srv.keepalives) == len(sent) >= 1 and all(e["hit"] for e in sent)
    assert all(len(ping["messages"]) == len(srv.requests[1]["messages"]) for ping in srv.keepalives)   # none earlier


def test_a_provider_without_explicit_cache_lifetimes_is_left_alone(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="sleep 0.8")], [say("done")]])
    try:
        h = make_session(tmp_path, srv.url + "/v1", cache_keepalive_s=0.2)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert len(srv.requests) == 2 and not journal(h, "cache_keepalive")


def test_where_the_api_refuses_an_empty_reply_one_token_is_streamed_instead(tmp_path, monkeypatch):
    srv = FakeAnthropic([[tool_use("bash", 1, command="sleep 1.2")], [text("done")]])
    srv.refuse_empty = True
    try:
        h = claude(tmp_path, srv.url, monkeypatch)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    sizes = [(k["max_tokens"], bool(k.get("stream"))) for k in srv.keepalives]
    assert sizes[:2] == [(0, False), (1, True)] and len(sizes) >= 3
    assert all(size == (1, True) for size in sizes[1:])                  # the refusal is asked for only once
    sent = journal(h, "cache_keepalive")
    assert len(sent) == len(sizes) - 1 and all(e["ok"] and e["output_tokens"] == 1 for e in sent)


def test_two_misses_in_a_row_end_the_keepalives_instead_of_paying_for_writes(tmp_path, monkeypatch):
    srv = FakeAnthropic([[tool_use("bash", 1, command="sleep 1.6")], [text("done")]])
    srv.keepalive_usage = {"input_tokens": 0, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 0}
    try:
        h = claude(tmp_path, srv.url, monkeypatch)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert len(srv.keepalives) == 2
    assert [e["hit"] for e in journal(h, "cache_keepalive")] == [False, False]
    assert meta(h)["cache_keepalive_cost_usd"] == pytest.approx(2 * 1000 * 1.25e-5)


def test_a_failed_keepalive_never_fails_the_command(tmp_path, monkeypatch):
    srv = FakeAnthropic([[tool_use("bash", 1, command="sleep 1.2; echo fine")], [text("done")]])
    srv.keepalive_error = (529, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    try:
        h = claude(tmp_path, srv.url, monkeypatch)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    failed = journal(h, "cache_keepalive")
    assert len(srv.keepalives) == 1 and len(failed) == 1         # tried again only after a pause, not in a loop
    assert failed[0]["ok"] is False and failed[0]["status"] == 529
    assert "fine" in json.dumps(transcript(h)) and "cache_keepalives" not in meta(h)


def test_the_timeout_still_kills_a_command_that_is_being_kept_warm(tmp_path, monkeypatch):
    srv, h = run(tmp_path, monkeypatch, [[tool_use("bash", 1, command="sleep 30", timeout_s=1)], [text("done")]],
                 cache_keepalive_max=1)
    assert "[killed after 1s timeout]" in json.dumps(transcript(h))
    assert len(srv.keepalives) == 1                              # cache_keepalive_max


def test_the_lifetime_runs_from_the_start_of_the_last_request_and_the_limit_from_the_prices(tmp_path):
    h = make_session(tmp_path, "http://127.0.0.1:1", provider="anthropic", cache_keepalive_s=240)
    mod = load_runtime(h)
    a = mod.Agent(h)
    a.log_to_stderr = False
    a.start()
    assert a._keepalive_due() is None                            # nothing has been cached yet
    a._cache_t0 = mod.now() - 100
    assert a._keepalive_due() is None                            # the last request cached nothing
    a._last_cache_tokens = 5000
    assert 139 < a._keepalive_due() <= 140
    a._cache_t0 = mod.now() - 500
    assert a._keepalive_due() == 0                               # overdue: at once
    assert a._keepalive_limit() == 9                             # 1e-5 to write, 1e-6 to read: a tenth refresh loses
    a.cfg.update(pricing_per_token=None, model="claude-fable-5-2")
    assert a._keepalive_limit() == 49                            # $10 to write, $0.20 to read
    a.cfg["cache_keepalive_max"] = 3
    a._keepalives = 3
    assert a._keepalive_due() is None
