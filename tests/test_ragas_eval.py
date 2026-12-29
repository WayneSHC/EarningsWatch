"""
Unit tests for src/core/ragas_eval.py.

Don't actually call ragas (heavy + costs money). Only tests:
  - is_available() returns False when ragas not installed (or True if installed)
  - aggregate() correctly averages per-query metric dicts
  - state_to_contexts() flattens AgentState.retrieved → list[str]
  - evaluate_query() gracefully returns {} when ragas unavailable
  - evaluate_query() gracefully returns {} when contexts empty / no API key
  - evaluate_query() full evaluation path (ragas mocked via sys.modules)
"""
import os
import sys
import types

import pandas as pd
import pytest

from src.core import ragas_eval


# ──────────────────────────────────────────────────────────────────────────
# is_available
# ──────────────────────────────────────────────────────────────────────────

class TestIsAvailable:
    def test_returns_bool(self):
        # Either True (ragas installed) or False — both valid; just ensure no crash
        assert isinstance(ragas_eval.is_available(), bool)


# ──────────────────────────────────────────────────────────────────────────
# aggregate
# ──────────────────────────────────────────────────────────────────────────

class TestAggregate:
    def test_empty_input(self):
        assert ragas_eval.aggregate([]) == {}

    def test_single_query(self):
        out = ragas_eval.aggregate([{"faithfulness": 0.8, "answer_relevancy": 0.9}])
        assert out == {"faithfulness": 0.8, "answer_relevancy": 0.9}

    def test_multiple_queries_averaged(self):
        out = ragas_eval.aggregate([
            {"faithfulness": 0.8, "answer_relevancy": 0.9},
            {"faithfulness": 0.6, "answer_relevancy": 0.7},
        ])
        assert out["faithfulness"] == 0.7
        assert out["answer_relevancy"] == 0.8

    def test_handles_partial_metrics(self):
        # Some queries have context_recall, others don't
        out = ragas_eval.aggregate([
            {"faithfulness": 0.8, "context_recall": 0.9},
            {"faithfulness": 0.6},  # missing context_recall
        ])
        assert out["faithfulness"] == 0.7
        assert out["context_recall"] == 0.9  # only one sample

    def test_rounds_to_4_decimals(self):
        out = ragas_eval.aggregate([
            {"faithfulness": 0.123456789},
            {"faithfulness": 0.987654321},
        ])
        # (0.123456789 + 0.987654321) / 2 = 0.555555555
        assert out["faithfulness"] == 0.5556


# ──────────────────────────────────────────────────────────────────────────
# state_to_contexts
# ──────────────────────────────────────────────────────────────────────────

class TestStateToContexts:
    def test_empty_state(self):
        assert ragas_eval.state_to_contexts({}) == []

    def test_no_retrieved(self):
        assert ragas_eval.state_to_contexts({"retrieved": None}) == []

    def test_flattens_quarters(self):
        state = {
            "retrieved": {
                "2024Q1": [
                    {"content": "AI demand strong", "quarter": "2024Q1"},
                    {"content": "Margin improving", "quarter": "2024Q1"},
                ],
                "2024Q2": [
                    {"content": "CoWoS supply tight", "quarter": "2024Q2"},
                ],
            }
        }
        out = ragas_eval.state_to_contexts(state)
        assert len(out) == 3
        assert "AI demand strong" in out
        assert "CoWoS supply tight" in out

    def test_skips_chunks_without_content(self):
        state = {
            "retrieved": {
                "2024Q1": [
                    {"content": "valid", "quarter": "2024Q1"},
                    {"quarter": "2024Q1"},  # no content key
                    {"content": "", "quarter": "2024Q1"},  # empty
                ]
            }
        }
        out = ragas_eval.state_to_contexts(state)
        assert out == ["valid"]

    def test_extracts_content_from_real_retriever_shape(self):
        """retriever 實際回傳的形狀是 {"id","score","payload":{"content":...}}。

        內容在 payload 底下。之前只讀頂層 "content" 會回空 list，導致 benchmark
        的 RAGAS 區塊被 `if ctxs and report:` 靜默跳過。這個測試把真實形狀釘住。
        """
        state = {
            "retrieved": {
                "2024Q1": [
                    {"id": "a1", "score": 0.9,
                     "payload": {"content": "毛利率 53%", "quarter": "2024Q1"}},
                    {"id": "a2", "score": 0.8,
                     "payload": {"content": "AI 需求強勁", "quarter": "2024Q1"}},
                ],
                "2024Q2": [
                    {"id": "b1", "score": 0.7,
                     "payload": {"content": "CoWoS 產能吃緊", "quarter": "2024Q2"}},
                ],
            }
        }
        out = ragas_eval.state_to_contexts(state)
        assert len(out) == 3
        assert "毛利率 53%" in out
        assert "CoWoS 產能吃緊" in out

    def test_skips_payload_without_content(self):
        state = {
            "retrieved": {
                "2024Q1": [
                    {"id": "a1", "payload": {"content": "有內容"}},
                    {"id": "a2", "payload": {"quarter": "2024Q1"}},  # 無 content
                    {"id": "a3", "payload": {"content": "   "}},     # 只有空白
                ]
            }
        }
        assert ragas_eval.state_to_contexts(state) == ["有內容"]

    def test_handles_non_dict_chunks(self):
        # Robust against malformed data
        state = {"retrieved": {"2024Q1": ["string", None, 123]}}
        out = ragas_eval.state_to_contexts(state)
        assert out == []


# ──────────────────────────────────────────────────────────────────────────
# evaluate_query — graceful degradation paths
# ──────────────────────────────────────────────────────────────────────────

class TestEvaluateQueryGuards:
    def test_empty_contexts_returns_empty(self, monkeypatch):
        # Force ragas as available so we hit the contexts-empty guard, not import guard
        monkeypatch.setattr(ragas_eval, "is_available", lambda: True)
        out = ragas_eval.evaluate_query("Q?", "A.", contexts=[])
        assert out == {}

    def test_missing_openai_key_returns_empty(self, monkeypatch):
        monkeypatch.setattr(ragas_eval, "is_available", lambda: True)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"])
        assert out == {}

    def test_unavailable_ragas_returns_empty(self, monkeypatch):
        # Pretend ragas not installed
        monkeypatch.setattr(ragas_eval, "is_available", lambda: False)
        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"])
        assert out == {}


# ──────────────────────────────────────────────────────────────────────────
# is_available — True path (mock modules in sys.modules)
# ──────────────────────────────────────────────────────────────────────────

class TestIsAvailableTrue:
    def test_returns_true_when_both_packages_present(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "ragas", types.ModuleType("ragas"))
        monkeypatch.setitem(sys.modules, "langchain_openai", types.ModuleType("langchain_openai"))
        assert ragas_eval.is_available() is True


# ──────────────────────────────────────────────────────────────────────────
# evaluate_query — full evaluation path (ragas mocked via sys.modules)
# ──────────────────────────────────────────────────────────────────────────

def _make_metric_modules(*, include_context_recall: bool = True) -> tuple:
    """Return (fake_ragas, fake_ragas_metrics, fake_datasets) module stubs."""
    faithfulness_obj = object()
    answer_relevancy_obj = object()
    context_precision_obj = object()
    context_recall_obj = object()

    fake_ragas_metrics = types.ModuleType("ragas.metrics")
    fake_ragas_metrics.faithfulness = faithfulness_obj
    fake_ragas_metrics.answer_relevancy = answer_relevancy_obj
    fake_ragas_metrics.context_precision = context_precision_obj
    # RAGAS 0.4 起改用 without-reference 變體（見 ragas_eval._build_judge 註解）
    fake_ragas_metrics.LLMContextPrecisionWithoutReference = (
        lambda *a, **k: context_precision_obj
    )
    if include_context_recall:
        fake_ragas_metrics.context_recall = context_recall_obj

    fake_ragas = types.ModuleType("ragas")

    class _FakeDataset:
        @staticmethod
        def from_dict(data):
            return _FakeDataset()

    fake_datasets = types.ModuleType("datasets")
    fake_datasets.Dataset = _FakeDataset

    return fake_ragas, fake_ragas_metrics, fake_datasets


def _patch_ragas(monkeypatch, fake_ragas, fake_ragas_metrics, fake_datasets):
    monkeypatch.setitem(sys.modules, "ragas", fake_ragas)
    monkeypatch.setitem(sys.modules, "ragas.metrics", fake_ragas_metrics)
    monkeypatch.setitem(sys.modules, "datasets", fake_datasets)
    monkeypatch.setattr(ragas_eval, "is_available", lambda: True)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    # evaluate_query 現在會自己組評審 LLM 與 embedding（_build_judge），這些
    # 都得是離線替身，否則單元測試會真的去打 API。
    fake_ragas_llms = types.ModuleType("ragas.llms")
    fake_ragas_llms.LangchainLLMWrapper = lambda llm: llm
    monkeypatch.setitem(sys.modules, "ragas.llms", fake_ragas_llms)

    fake_ragas_emb = types.ModuleType("ragas.embeddings")
    fake_ragas_emb.LangchainEmbeddingsWrapper = lambda emb: emb
    monkeypatch.setitem(sys.modules, "ragas.embeddings", fake_ragas_emb)

    fake_run_config = types.ModuleType("ragas.run_config")
    fake_run_config.RunConfig = lambda **kwargs: types.SimpleNamespace(**kwargs)
    monkeypatch.setitem(sys.modules, "ragas.run_config", fake_run_config)

    fake_langchain_openai = types.ModuleType("langchain_openai")
    fake_langchain_openai.ChatOpenAI = lambda **kwargs: types.SimpleNamespace(**kwargs)
    monkeypatch.setitem(sys.modules, "langchain_openai", fake_langchain_openai)


class TestEvaluateQueryFull:
    def _standard_df(self):
        return pd.DataFrame({
            "faithfulness": [0.9],
            "answer_relevancy": [0.8],
            "context_precision": [0.7],
            "question": ["Q?"],
            "answer": ["A."],
            "contexts": [["ctx"]],
        })

    def _result_obj(self, df):
        class _FakeResult:
            def to_pandas(self_):
                return df
        return _FakeResult()

    def test_returns_numeric_metric_scores(self, monkeypatch):
        fake_ragas, fake_ragas_metrics, fake_datasets = _make_metric_modules()
        fake_ragas.evaluate = lambda dataset, metrics, **kw: self._result_obj(self._standard_df())
        _patch_ragas(monkeypatch, fake_ragas, fake_ragas_metrics, fake_datasets)

        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"])
        assert out["faithfulness"] == pytest.approx(0.9)
        assert out["answer_relevancy"] == pytest.approx(0.8)
        assert out["context_precision"] == pytest.approx(0.7)

    def test_non_metric_columns_filtered_out(self, monkeypatch):
        fake_ragas, fake_ragas_metrics, fake_datasets = _make_metric_modules()
        fake_ragas.evaluate = lambda dataset, metrics, **kw: self._result_obj(self._standard_df())
        _patch_ragas(monkeypatch, fake_ragas, fake_ragas_metrics, fake_datasets)

        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"])
        assert "question" not in out
        assert "answer" not in out
        assert "contexts" not in out

    def test_empty_df_returns_empty_dict(self, monkeypatch):
        fake_ragas, fake_ragas_metrics, fake_datasets = _make_metric_modules()
        fake_ragas.evaluate = lambda dataset, metrics, **kw: self._result_obj(pd.DataFrame())
        _patch_ragas(monkeypatch, fake_ragas, fake_ragas_metrics, fake_datasets)

        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"])
        assert out == {}

    def test_exception_in_evaluate_returns_empty_and_prints(self, monkeypatch, capsys):
        fake_ragas, fake_ragas_metrics, fake_datasets = _make_metric_modules()
        def _boom(dataset, metrics):
            raise RuntimeError("API failure")
        fake_ragas.evaluate = _boom
        _patch_ragas(monkeypatch, fake_ragas, fake_ragas_metrics, fake_datasets)

        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"])
        assert out == {}
        assert "[RAGAS]" in capsys.readouterr().out

    def test_unknown_metrics_arg_returns_empty(self, monkeypatch):
        fake_ragas, fake_ragas_metrics, fake_datasets = _make_metric_modules()
        fake_ragas.evaluate = lambda dataset, metrics, **kw: self._result_obj(self._standard_df())
        _patch_ragas(monkeypatch, fake_ragas, fake_ragas_metrics, fake_datasets)

        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"],
                                         metrics=["nonexistent_metric"])
        assert out == {}

    def test_ground_truth_does_not_enable_context_recall(self, monkeypatch):
        """benchmark 傳入的 ground_truth 是「測項描述」而非人工標註的參考答案。

        拿它當 reference 算出來的 context_recall 不可信，因此即使呼叫端提供了
        ground_truth，也不該把 context_recall 混進結果。要啟用此 metric，必須
        先建立真正的黃金答案集。
        """
        fake_ragas, fake_ragas_metrics, fake_datasets = _make_metric_modules(
            include_context_recall=True
        )
        df = pd.DataFrame({
            "faithfulness": [0.85],
            "context_recall": [0.75],
            "question": ["Q?"],
        })
        fake_ragas.evaluate = lambda dataset, metrics, **kw: self._result_obj(df)
        _patch_ragas(monkeypatch, fake_ragas, fake_ragas_metrics, fake_datasets)

        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"],
                                         ground_truth="expected answer")
        assert "faithfulness" in out
        assert "context_recall" not in out

    def test_context_recall_import_error_silenced(self, monkeypatch):
        # context_recall attr absent → ImportError is caught silently
        fake_ragas, fake_ragas_metrics, fake_datasets = _make_metric_modules(
            include_context_recall=False
        )
        fake_ragas.evaluate = lambda dataset, metrics, **kw: self._result_obj(self._standard_df())
        _patch_ragas(monkeypatch, fake_ragas, fake_ragas_metrics, fake_datasets)

        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"],
                                         ground_truth="GT")
        assert isinstance(out, dict)

    def test_non_numeric_cell_skipped_without_error(self, monkeypatch):
        fake_ragas, fake_ragas_metrics, fake_datasets = _make_metric_modules()
        df = pd.DataFrame({
            "faithfulness": [0.9],
            "answer_relevancy": ["not-a-number"],
        })
        fake_ragas.evaluate = lambda dataset, metrics, **kw: self._result_obj(df)
        _patch_ragas(monkeypatch, fake_ragas, fake_ragas_metrics, fake_datasets)

        out = ragas_eval.evaluate_query("Q?", "A.", contexts=["ctx"])
        assert "faithfulness" in out
        assert "answer_relevancy" not in out


# ──────────────────────────────────────────────────────────────────────────
# _build_judge — OpenAI judge parameters
# ──────────────────────────────────────────────────────────────────────────

class TestOpenAIJudge:
    """GPT-6 accepts `temperature` only when reasoning_effort is "none", and
    RAGAS always sets a temperature."""

    @pytest.fixture(autouse=True)
    def _fakes(self, monkeypatch):
        _patch_ragas(monkeypatch, *_make_metric_modules())
        core = types.ModuleType("langchain_core")
        emb = types.ModuleType("langchain_core.embeddings")
        emb.Embeddings = object
        monkeypatch.setitem(sys.modules, "langchain_core", core)
        monkeypatch.setitem(sys.modules, "langchain_core.embeddings", emb)
        monkeypatch.delenv("RAGAS_JUDGE_PROVIDER", raising=False)
        monkeypatch.delenv("RAGAS_JUDGE_MODEL", raising=False)

    def test_default_judge_turns_reasoning_off(self):
        llm, _ = ragas_eval._build_judge()
        assert llm.model == "gpt-6-luna"
        assert llm.reasoning_effort == "none"
        assert llm.temperature == 0

    def test_non_reasoning_judge_gets_no_effort(self, monkeypatch):
        monkeypatch.setenv("RAGAS_JUDGE_MODEL", "gpt-4.1")
        llm, _ = ragas_eval._build_judge()
        assert llm.model == "gpt-4.1"
        assert not hasattr(llm, "reasoning_effort")

    def test_anthropic_judge_uses_project_secret(self, monkeypatch):
        fake = types.ModuleType("langchain_anthropic")
        fake.ChatAnthropic = lambda **kwargs: types.SimpleNamespace(**kwargs)
        monkeypatch.setitem(sys.modules, "langchain_anthropic", fake)
        monkeypatch.setattr("src.core.secrets.get_secret", lambda name: f"secret-{name}")
        monkeypatch.setenv("RAGAS_JUDGE_PROVIDER", "anthropic")

        llm, _ = ragas_eval._build_judge()

        assert llm.model == "claude-sonnet-4-6"
        assert llm.api_key == "secret-ANTHROPIC_API_KEY"

    def test_embeddings_reuse_the_project_embedder(self, monkeypatch):
        fake = types.ModuleType("src.ingestion.embedder")
        fake.embed_query_texts = lambda texts: [[float(len(t))] for t in texts]
        monkeypatch.setitem(sys.modules, "src.ingestion.embedder", fake)

        _, embeddings = ragas_eval._build_judge()

        assert embeddings.embed_documents(["a", "bb"]) == [[1.0], [2.0]]
        assert embeddings.embed_query("ccc") == [3.0]


class TestEnsureOpenAIKey:
    """A comment left in .env ("# → Secret Manager") must not be used as a key."""

    def test_usable_env_key_is_kept(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        assert ragas_eval._ensure_openai_key() is True

    @pytest.mark.parametrize("placeholder", ["", "# managed elsewhere", "→ Secret Manager"])
    def test_placeholder_is_replaced_from_secret_manager(self, monkeypatch, placeholder):
        monkeypatch.setenv("OPENAI_API_KEY", placeholder)
        monkeypatch.setattr("src.core.secrets.get_secret", lambda name: "real-key")
        assert ragas_eval._ensure_openai_key() is True
        assert os.environ["OPENAI_API_KEY"] == "real-key"

    def test_no_usable_key_anywhere(self, monkeypatch):
        def unavailable(name):
            raise RuntimeError("secret manager down")
        monkeypatch.setenv("OPENAI_API_KEY", "# managed elsewhere")
        monkeypatch.setattr("src.core.secrets.get_secret", unavailable)
        assert ragas_eval._ensure_openai_key() is False


class TestEnvInt:
    @pytest.mark.parametrize("raw,expected", [
        ("", 30), ("12", 12), ("abc", 30), ("0", 30), ("-5", 30),
    ])
    def test_invalid_values_fall_back_to_default(self, monkeypatch, raw, expected):
        monkeypatch.setenv("RAGAS_MAX_CONTEXTS", raw)
        assert ragas_eval._env_int("RAGAS_MAX_CONTEXTS", 30) == expected
