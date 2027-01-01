"""Unit tests for B-07 SmartRouter learned classifier and MODELS.md auto-registry."""

from __future__ import annotations

from pathlib import Path

from zelyr.engine.models_registry import (
    OpenAICompatibleDiscoveryAdapter,
    RegistryModel,
    parse_models_md,
    sync_models_registry,
)
from zelyr.engine.smart_router import (
    DiscoveredModel,
    match_profile_to_model,
    route_with_classifier,
)
from zelyr.engine.task_classifier import (
    DOMAINS,
    TaskProfileClassifier,
    default_model_artifact_path,
    load_labeled_split,
)

ROOT = Path(__file__).resolve().parents[1]


class TestModelsRegistry:
    def test_sync_preserves_manual_edits_and_reports_delta(self, tmp_path: Path) -> None:
        md = tmp_path / "MODELS.md"
        initial = [
            DiscoveredModel(provider="ollama", name="alpha:1b", size_gb=1.0),
            DiscoveredModel(provider="ollama", name="beta:8b", size_gb=5.0),
        ]
        s1 = sync_models_registry(md, discovered=initial)
        assert s1.total == 2
        assert set(s1.added) == {"ollama/alpha:1b", "ollama/beta:8b"}
        assert s1.removed == ()

        # Simulate manual edit: disable beta and customize notes for alpha.
        raw = md.read_text(encoding="utf-8")
        raw = raw.replace("auto-discovered", "custom-note", 1)
        raw = raw.replace("| yes | auto-discovered |", "| no | disabled-by-user |", 1)
        md.write_text(raw, encoding="utf-8")

        # Re-sync: alpha stays, beta disappears, gamma arrives.
        updated = [
            DiscoveredModel(provider="ollama", name="alpha:1b", size_gb=1.1),
            DiscoveredModel(provider="strata", name="gamma-vision:7b", size_gb=4.5, capabilities=("vision", "tool-calling")),
        ]
        s2 = sync_models_registry(md, discovered=updated)
        assert s2.added == ("strata/gamma-vision:7b",)
        assert s2.removed == ("ollama/beta:8b",)
        assert s2.unchanged == ("ollama/alpha:1b",)

        parsed = {m.selector: m for m in parse_models_md(md)}
        assert parsed["ollama/alpha:1b"].notes == "custom-note"
        assert parsed["ollama/alpha:1b"].size_gb == 1.1
        assert parsed["ollama/beta:8b"].installed is False
        assert parsed["ollama/beta:8b"].enabled is False
        assert parsed["strata/gamma-vision:7b"].vision is True

    def test_openai_compatible_adapter_handles_no_base_url(self) -> None:
        adapter = OpenAICompatibleDiscoveryAdapter(provider="custom-openai", base_url=None)
        assert adapter.discover() == []


class TestTaskProfileClassifier:
    def test_dev_and_held_out_splits_are_disjoint(self) -> None:
        dev = load_labeled_split(ROOT / "zelyr" / "eval" / "smart_router_dev.jsonl")
        ho = load_labeled_split(ROOT / "zelyr" / "eval" / "smart_router_held_out.jsonl")
        assert dev and ho
        dev_prompts = {r["prompt"].strip().lower() for r in dev}
        ho_prompts = {r["prompt"].strip().lower() for r in ho}
        assert not (dev_prompts & ho_prompts)

    def test_trained_artifact_accuracy_and_latency(self) -> None:
        art = default_model_artifact_path()
        assert art.is_file()
        clf = TaskProfileClassifier.load(art)
        ho = load_labeled_split(ROOT / "zelyr" / "eval" / "smart_router_held_out.jsonl")

        correct = 0
        latencies = []
        for row in ho:
            pred = clf.predict(row["prompt"])
            assert pred.domain in DOMAINS
            assert 0.0 <= pred.complexity <= 1.0
            latencies.append(pred.latency_ms)
            if pred.domain == row["domain"]:
                correct += 1
        assert correct / len(ho) >= 0.85
        assert sorted(latencies)[int(len(latencies) * 0.95)] < 10.0


class TestDeterministicMatcher:
    def test_matcher_respects_enabled_installed_vision_and_complexity(self) -> None:
        models = [
            RegistryModel("ollama/tiny:1b", "ollama", "tiny:1b", 1.0, "tiny", ("casual", "file_lookup"), False, True, 0.35, True, True),
            RegistryModel("ollama/coder:7b", "ollama", "coder:7b", 4.5, "medium", ("coding", "sysadmin"), False, True, 0.80, True, True),
            RegistryModel("ollama/giant:32b", "ollama", "giant:32b", 20.0, "large", ("casual", "coding", "reasoning"), False, True, 1.0, True, True),
            RegistryModel("ollama/vis:8b", "ollama", "vis:8b", 5.5, "medium", ("vision", "casual"), True, True, 0.80, True, True),
            RegistryModel("ollama/off:7b", "ollama", "off:7b", 4.0, "medium", ("coding",), False, True, 0.90, True, False),
            RegistryModel("ollama/gone:7b", "ollama", "gone:7b", 4.0, "medium", ("coding",), False, True, 0.90, False, True),
        ]
        assert match_profile_to_model("casual", 0.15, models).selector == "ollama/tiny:1b"
        assert match_profile_to_model("coding", 0.65, models).selector == "ollama/coder:7b"
        assert match_profile_to_model("reasoning", 0.92, models).selector == "ollama/giant:32b"
        assert match_profile_to_model("vision", 0.60, models).selector == "ollama/vis:8b"

    def test_route_with_classifier_end_to_end(self, tmp_path: Path) -> None:
        md = tmp_path / "MODELS.md"
        sync_models_registry(
            md,
            discovered=[
                DiscoveredModel("ollama", "tiny:1b", 1.0),
                DiscoveredModel("ollama", "qwen2.5-coder:7b", 4.7, ("coding",)),
                DiscoveredModel("ollama", "gemma4:12b", 8.0, ("vision",)),
            ],
        )
        d = route_with_classifier("inspect this screenshot.png for clipping", models_md_path=md)
        assert d is not None
        assert d.mode == "classifier"
        assert d.bucket == "vision"
        assert d.model == "gemma4:12b"


class TestRouterCLI:
    def test_router_sync_and_classifier_status_cli(self, tmp_path: Path) -> None:
        import json
        import subprocess
        import sys

        md = tmp_path / "MODELS.md"
        p_sync = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "router", "sync", "--path", str(md), "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert p_sync.returncode == 0
        payload = json.loads(p_sync.stdout)
        assert payload["path"] == str(md)
        assert isinstance(payload["total"], int)
        assert md.is_file()

        p_clf = subprocess.run(
            [
                sys.executable,
                "-m",
                "zelyr.cli.main",
                "router",
                "status",
                "--classifier",
                "--prompt",
                "check UI layout overlap in capture.png",
                "--json",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert p_clf.returncode == 0
        dec = json.loads(p_clf.stdout)
        assert dec["mode"] == "classifier"
        assert dec["bucket"] == "vision"
