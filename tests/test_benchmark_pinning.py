"""
Benchmark runs must use one LLM backend and stop when it fails.

The agent swallows LLM exceptions and degrades (a failed contradiction check
reads as "no contradiction"), so these tests use a fake agent that does the same.
"""
import importlib
import json
import sys
import types

import pytest

from src.core import llm_client as lc


@pytest.fixture(autouse=True)
def _unpin():
    lc.unpin_backend()
    yield
    lc.unpin_backend()


@pytest.fixture
def calls(monkeypatch):
    """Backends that were actually called; gemini fails, everything else works."""
    seen = []

    def fake_dispatch(backend, prompt, model, max_tokens):
        seen.append(backend)
        if backend == "gemini":
            raise RuntimeError("429 quota exceeded")
        return "ok", 1, 1

    monkeypatch.setattr(lc, "_dispatch", fake_dispatch)
    return seen


class TestPinBackend:
    def test_unpinned_still_falls_back(self, calls):
        assert lc.chat("hi") == "ok"
        assert calls == ["gemini", "openai"]

    def test_pinned_failure_does_not_fall_back(self, calls):
        assert lc.pin_backend() == "gemini"
        with pytest.raises(lc.LLMPinnedBackendError) as exc:
            lc.chat("hi")
        assert calls == ["gemini"]
        assert "gemini" in str(exc.value)
        assert "quota exceeded" not in str(exc.value)  # raw SDK text stays out

    def test_failure_is_latched_and_costs_no_more_calls(self, calls):
        lc.pin_backend("gemini")
        for _ in range(3):
            with pytest.raises(lc.LLMPinnedBackendError):
                lc.chat("hi")
        assert calls == ["gemini"]
        with pytest.raises(lc.LLMPinnedBackendError):
            lc.check_pinned_backend()

    def test_unclassified_error_is_latched_too(self, monkeypatch):
        def boom(*a):
            raise RuntimeError("bad payload")
        monkeypatch.setattr(lc, "_dispatch", boom)
        lc.pin_backend("gemini")
        with pytest.raises(lc.LLMPinnedBackendError):
            lc.chat("hi")
        with pytest.raises(lc.LLMPinnedBackendError):
            lc.check_pinned_backend()

    def test_transient_error_retries_the_same_backend(self, monkeypatch):
        seen = []

        def flaky(backend, prompt, model, max_tokens):
            seen.append(backend)
            if len(seen) == 1:
                raise RuntimeError("connection reset by peer")
            return "ok", 1, 1

        monkeypatch.setattr(lc, "_dispatch", flaky)
        monkeypatch.setattr(lc.time, "sleep", lambda s: None)
        lc.pin_backend("gemini")
        assert lc.chat("hi") == "ok"
        assert seen == ["gemini", "gemini"]
        lc.check_pinned_backend()

    def test_pin_again_and_unpin_clear_the_failure(self, calls):
        lc.pin_backend("gemini")
        with pytest.raises(lc.LLMPinnedBackendError):
            lc.chat("hi")
        lc.pin_backend("openai")
        assert lc.chat("hi") == "ok"
        lc.unpin_backend()
        assert lc.chat("hi") == "ok"
        assert calls == ["gemini", "openai", "gemini", "openai"]

    def test_pin_rejects_unknown_or_keyless_backend(self):
        with pytest.raises(ValueError, match="未知後端"):
            lc.pin_backend("nope")
        with pytest.raises(ValueError, match="COHERE_API_KEY"):
            lc.pin_backend("cohere")


@pytest.fixture
def benchmark(monkeypatch):
    # Keep a developer's real .env out of the test process.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    module = importlib.import_module("tests.benchmark")

    def fake_run_agent(**kwargs):
        try:
            lc.chat("hi")
            found = True
        except Exception:
            found = False
        return {"contradictions": [{"analysis": {"has_contradiction": found}}]}

    graph = types.ModuleType("src.agent.graph")
    graph.run_agent = fake_run_agent
    monkeypatch.setitem(sys.modules, "src.agent.graph", graph)
    return module


@pytest.mark.parametrize("kind", [
    "contradiction", "hallucination", "citation", "reflection", "outofcorpus",
])
def test_benchmark_stops_when_backend_fails(
    benchmark, calls, monkeypatch, tmp_path, capsys, kind
):
    out = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["benchmark.py", "--type", kind, "--output", str(out)])
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code == 2
    assert calls == ["gemini"]
    assert not out.exists()
    assert "評測中止" in capsys.readouterr().out


def test_benchmark_records_the_backend_it_used(benchmark, calls, monkeypatch, tmp_path):
    out = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", [
        "benchmark.py", "--type", "contradiction", "--backend", "openai",
        "--output", str(out),
    ])
    benchmark.main()
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["backend"] == "openai"
    assert report["models"] == lc.BACKEND_MODELS["openai"]
    assert set(calls) == {"openai"}


def test_benchmark_without_a_usable_backend_exits(benchmark, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["benchmark.py", "--backend", "cohere"])
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code == 2
