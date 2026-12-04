"""Tests for the Inspect log analysis tooling.

Covers evals/civbench_resample.py, evals/export_brilliant_moves.py and
scripts/inspect-log-analysis/. These need the `evals` / `scout` / `analysis`
extras; each test group is skipped when its dependencies are not installed.
No model API and no game are involved — logs are produced with Inspect's
built-in mock model.
"""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
ANALYSIS_DIR = ROOT / "scripts" / "inspect-log-analysis"

pytest.importorskip("inspect_ai")

# evals/ is imported as a package from the project root
sys.path.insert(0, str(ROOT))


def _load_script(name: str):
    """Import a script from scripts/inspect-log-analysis/ (not a package)."""
    spec = importlib.util.spec_from_file_location(
        f"inspect_log_analysis_{name}", ANALYSIS_DIR / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _msg(role: str, tool: str | None = None):
    calls = [SimpleNamespace(function=tool, arguments={})] if tool else []
    return SimpleNamespace(role=role, tool_calls=calls, text="")


# ---------------------------------------------------------------------------
# civbench_resample: MCP schema -> ToolDef
# ---------------------------------------------------------------------------


class TestResampleToolDefs:
    def test_optional_param_keeps_its_type(self):
        from evals.civbench_resample import _mcp_tool_to_tooldef

        mcp_tool = SimpleNamespace(
            name="unit_action",
            description="Act with a unit.",
            inputSchema={
                "type": "object",
                "properties": {
                    "unit_id": {"title": "Unit Id", "type": "integer"},
                    "target_x": {
                        "anyOf": [{"type": "integer"}, {"type": "null"}],
                        "default": None,
                        "title": "Target X",
                    },
                },
                "required": ["unit_id"],
            },
        )

        tooldef = _mcp_tool_to_tooldef(mcp_tool)
        props = tooldef.parameters.properties

        assert tooldef.name == "unit_action"
        assert tooldef.parameters.required == ["unit_id"]
        assert props["unit_id"].type == "integer"
        # MCP expresses Optional[int] as anyOf — it must not collapse to "no type"
        assert [p.type for p in props["target_x"].anyOf] == ["integer", "null"]
        # Inspect requires a description on every parameter
        assert props["target_x"].description == "target_x"

    def test_every_server_tool_converts_with_typed_params(self):
        from evals.civbench_resample import _load_mcp_tooldefs

        tooldefs = _load_mcp_tooldefs()

        assert len({t.name for t in tooldefs}) == len(tooldefs) > 0
        untyped = [
            (t.name, name)
            for t in tooldefs
            for name, p in t.parameters.properties.items()
            if p.type is None and not p.anyOf
        ]
        assert untyped == []


# ---------------------------------------------------------------------------
# analyze_resample: which message counts as the resampled action
# ---------------------------------------------------------------------------


class TestResampledMessage:
    @pytest.fixture(scope="class")
    def mod(self):
        return _load_script("analyze_resample")

    def test_takes_the_message_generated_after_the_prefix(self, mod):
        sample = SimpleNamespace(
            metadata={"prefix_length": 3},
            messages=[
                _msg("user"),
                _msg("assistant", "get_game_overview"),
                _msg("tool"),
                _msg("assistant", "end_turn"),
            ],
        )

        msg = mod._resampled_message(sample, default_prefix_length=3)

        assert msg.tool_calls[0].function == "end_turn"

    def test_failed_epoch_does_not_fall_back_to_a_prefix_turn(self, mod):
        # generation failed: the sample holds the replayed prefix only
        sample = SimpleNamespace(
            metadata={"prefix_length": 3},
            messages=[
                _msg("user"),
                _msg("assistant", "get_game_overview"),
                _msg("tool"),
            ],
        )

        assert mod._resampled_message(sample, default_prefix_length=3) is None

    def test_uses_truncate_index_when_metadata_is_missing(self, mod):
        sample = SimpleNamespace(
            metadata=None,
            messages=[
                _msg("user"),
                _msg("assistant", "get_game_overview"),
                _msg("tool"),
            ],
        )

        assert mod._resampled_message(sample, default_prefix_length=3) is None


# ---------------------------------------------------------------------------
# analysis.py / figures.py over a real (mock-model) .eval log
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def mock_log_dir(tmp_path_factory):
    from inspect_ai import Task, eval
    from inspect_ai.dataset import Sample
    from inspect_ai.solver import generate

    path = tmp_path_factory.mktemp("logs")
    eval(
        Task(dataset=[Sample(input="hello")], solver=generate()),
        model="mockllm/model",
        log_dir=str(path),
        display="none",
    )
    return path


@pytest.fixture
def log_dir(mock_log_dir, monkeypatch):
    # On Windows, Inspect turns file://C:/dir/x.eval into /dir/x.eval when it
    # reads a log header, which only resolves from the same drive. The temp
    # dir is often on another drive than the checkout, so read from inside it.
    monkeypatch.chdir(mock_log_dir)
    return mock_log_dir


class TestTokenUsage:
    @pytest.fixture(scope="class")
    def mod(self):
        return _load_script("analysis")

    def test_aggregates_one_log_per_model(self, mod, log_dir):
        report = mod.token_usage(log_dir)

        assert report.files_read == 1
        assert report.files_skipped == 0
        assert report.files_without_usage == 0
        assert report.by_status == {"success": 1}
        totals = report.by_model["mockllm/model"]
        assert totals.logs == 1
        assert totals.total_tokens > 0
        assert report.grand_total().total_tokens == totals.total_tokens

    def test_cost_is_not_reported_as_zero_when_absent(self, mod, log_dir):
        report = mod.token_usage(log_dir)

        assert report.by_model["mockllm/model"].total_cost is None
        assert "n/a" in mod.format_report(report)

    def test_recorded_costs_are_summed(self, mod):
        totals = mod.UsageTotals()
        totals.add_cost(None)
        assert totals.total_cost is None
        totals.add_cost(1.5)
        totals.add_cost(0.25)
        assert totals.total_cost == 1.75


class TestFigures:
    @pytest.fixture(scope="class")
    def mod(self):
        pytest.importorskip("pandas")
        pytest.importorskip("matplotlib")
        import matplotlib

        matplotlib.use("Agg")
        return _load_script("figures")

    def test_components_add_up_to_total(self, mod, log_dir):
        df = mod.collect(log_dir)

        assert len(df) == 1
        row = df.iloc[0]
        components = [c for c, _, _ in mod.COMPONENTS]
        assert sum(int(row[c]) for c in components) == int(row["total_tokens"])
        assert row["sample_errors"] == 0
        assert row["sample_limits"] == ""

    def test_summary_is_ascii(self, mod, log_dir):
        # printed to consoles that may be cp1252
        mod.summarise(mod.collect(log_dir)).encode("ascii")

    def test_writes_figures(self, mod, log_dir, tmp_path):
        df = mod.collect(log_dir)

        mod.fig_composition(df, tmp_path / "composition.png")
        mod.fig_per_run(df, tmp_path / "per_run.png")

        assert (tmp_path / "composition.png").stat().st_size > 0
        assert (tmp_path / "per_run.png").stat().st_size > 0


# ---------------------------------------------------------------------------
# export_brilliant_moves: decoding Scout's result columns
# ---------------------------------------------------------------------------


class TestBrilliantMovesExport:
    @pytest.fixture(scope="class")
    def mod(self):
        pytest.importorskip("inspect_scout")
        pytest.importorskip("pandas")
        import evals.export_brilliant_moves as module

        return module

    def test_metadata_arrives_as_a_json_string(self, mod):
        metadata = (
            '{"stop_reason": "tool_calls", "category": "diplomacy", "summary": "x"}'
        )

        assert mod._meta(metadata, "category") == "diplomacy"
        assert mod._meta(metadata, "missing") == ""
        assert mod._meta({"category": "economic"}, "category") == "economic"
        assert mod._meta(None, "category") == ""
        assert mod._meta("not json", "category") == ""

    def test_message_id_is_the_last_input_id(self, mod):
        # single-message scanners
        assert mod._judged_message_id('["m1"]') == "m1"
        # context windows end at the focus turn
        assert mod._judged_message_id('["m1", "m2", "m3"]') == "m3"
        assert mod._judged_message_id(["m1", "m2"]) == "m2"
        assert mod._judged_message_id("[]") == ""
        assert mod._judged_message_id(None) == ""

    def test_default_output_path_is_inside_the_scan_dir(self, mod):
        out = Path(mod.default_out_path("scans/scan_id=abc/"))

        assert out == Path("scans/scan_id=abc") / "brilliant_moves.csv"
