import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from build_registry import build_models, cost_tier, validate  # noqa: E402

MODELS_DEV = {
    "anthropic": {
        "name": "Anthropic",
        "models": {
            "claude-opus-5-5": {
                "id": "claude-opus-5-5",
                "name": "Claude Opus 5.5",
                "family": "claude",
                "canonical_model_id": "anthropic/claude-opus-5-5",
                "reasoning": True,
                "reasoning_options": [{"type": "effort", "values": ["low", "medium", "high"]}],
                "tool_call": True,
                "structured_output": True,
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": 1000000, "output": 128000},
                "cost": {"input": 4, "output": 20, "cache_read": 0.2, "cache_write": 5},
            }
        },
    },
    "reseller": {
        "name": "Reseller",
        "models": {
            "anthropic/claude-opus-5.5": {
                "id": "anthropic/claude-opus-5.5",
                "name": "Claude Opus 5.5",
                "canonical_model_id": "anthropic/claude-opus-5-5",
                "reasoning": True,
                "tool_call": True,
                "modalities": {"input": ["text"], "output": ["text"]},
                "limit": {"context": 1000000, "output": 128000},
                "cost": {"input": 6, "output": 30},
            }
        },
    },
}

OPENROUTER = {"data": [{"id": "anthropic/claude-opus-5.5", "context_length": 1000000,
                        "pricing": {"prompt": "0.000004", "completion": "0.00002"}}]}
LITELLM = {"anthropic/claude-opus-5-5": {"input_cost_per_token": 4e-06,
                                         "output_cost_per_token": 2e-05,
                                         "max_input_tokens": 1000000}}


def test_dedupes_by_canonical_id():
    models = build_models(MODELS_DEV, OPENROUTER, LITELLM)
    assert len(models) == 1
    m = models[0]
    assert m["id"] == "anthropic/claude-opus-5-5"
    assert m["providerCount"] == 2
    assert m["pricing"]["inputMedian"] == 5
    assert m["pricing"]["outputMedian"] == 25
    assert m["capabilities"]["effortValues"] == ["high", "low", "medium"]
    assert m["crossChecks"]["openrouter"]["inputPer1M"] == 4
    assert m["crossChecks"]["litellm"]["outputPer1M"] == 20
    assert m["fit"]["capabilityTier"] is None


def test_cost_tiers():
    assert cost_tier(None) is None
    assert cost_tier(0) == "free"
    assert cost_tier(0.1) == "very-low"
    assert cost_tier(1) == "low"
    assert cost_tier(5) == "medium"
    assert cost_tier(10) == "high"
    assert cost_tier(100) == "very-high"


def test_validate_refuses_tiny_registry():
    try:
        validate([{"id": "a/b", "name": "B"}])
    except ValueError:
        return
    raise AssertionError("validate should refuse a tiny registry")




def test_attach_arena():
    from build_registry import attach_arena, split_effort
    assert split_effort("Claude Opus 5.5 (Max)") == ("Claude Opus 5.5", "max")
    models = build_models(MODELS_DEV, OPENROUTER, LITELLM)
    rows = [{"subset": "agent_capability", "category": "overall",
             "modelName": "Claude Opus 5.5", "arenaModelName": "Claude Opus 5.5 (Max)",
             "organization": "anthropic", "effort": "max", "score": 1377.6,
             "scoreLower": 1351.0, "scoreUpper": 1404.2, "count": 10085,
             "rank": 3, "publishDate": "2026-12-18"}]
    assert attach_arena(models, rows) == 1
    assert models[0]["fit"]["capabilityTier"] == "frontier"
    assert models[0]["arena"]["license"] == "CC-BY-4.0"

def test_attach_promotions():
    from build_registry import attach_promotions
    models = build_models(MODELS_DEV, OPENROUTER, LITELLM)
    assert models[0]["fit"]["hasFreeTier"] is False
    promos = [
        {"modelId": "anthropic/claude-opus-5-5", "provider": "opencode",
         "kind": "free-tier", "note": "Free via OpenCode.",
         "observedAt": "2026-12-19", "expiresAt": None, "source": "owner observation"},
        {"modelId": "anthropic/claude-opus-5-5", "provider": "gone",
         "kind": "free-tier", "note": "Expired offer.",
         "observedAt": "2026-01-01", "expiresAt": "2026-06-01", "source": "owner observation"},
        {"modelId": "nope/missing", "provider": "opencode",
         "kind": "free-tier", "note": "Unknown model.",
         "observedAt": "2026-12-19", "expiresAt": None, "source": "owner observation"},
    ]
    assert attach_promotions(models, promos, today="2026-12-19") == 1
    assert models[0]["fit"]["hasFreeTier"] is True
    assert len(models[0]["promotions"]) == 1
    assert models[0]["promotions"][0]["provider"] == "opencode"
    # A free offer never invents a capability tier.
    assert models[0]["fit"]["capabilityTier"] is None


def test_failed_source_keeps_last_good_data():
    import tempfile
    from build_registry import main
    many = {"anthropic": {"name": "Anthropic", "models": {
        f"m-{i}": {"name": f"Model {i}", "canonical_model_id": f"anthropic/m-{i}"} for i in range(120)}}}
    row = {"subset": "agent_capability", "category": "overall", "modelName": "Model 1",
           "organization": "anthropic", "score": 1300.0}
    router = {"data": [{"id": "anthropic/m-1", "pricing": {"prompt": "0.000001", "completion": "0.000002"}}]}
    with tempfile.TemporaryDirectory() as tmp:
        src, out = Path(tmp), Path(tmp) / "registry.json"
        def put(name, data):
            (src / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
        def build():
            assert main(["--out", str(out), "--source-dir", tmp]) == 0
            return json.loads(out.read_text(encoding="utf-8"))
        for name, data in [("models_dev", many), ("openrouter", router), ("litellm", {}), ("lmarena", [row])]:
            put(name, data)
        first = build()
        (src / "lmarena.json").unlink()
        (src / "openrouter.json").unlink()
        build()
        third = build()  # repeated failures keep the original fetch date
        model = next(m for m in third["models"] if m["id"] == "anthropic/m-1")
        assert model["fit"]["capabilityTier"]
        assert model["crossChecks"]["openrouter"]["inputPer1M"] == 1
        for name in ("lmarena", "openrouter"):
            status = third["sources"][name]
            assert status["status"] == "stale" and status["lastError"]
            assert status["fetchedAt"] == first["sources"][name]["fetchedAt"]
        assert b"\r" not in out.read_bytes()


if __name__ == "__main__":
    test_dedupes_by_canonical_id()
    test_cost_tiers()
    test_validate_refuses_tiny_registry()
    test_attach_arena()
    test_attach_promotions()
    test_failed_source_keeps_last_good_data()
    print("all tests passed")
