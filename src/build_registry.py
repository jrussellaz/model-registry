#!/usr/bin/env python3
"""Build registry.json from public model data sources.

Sources (public, no key required):
  - models.dev api.json        primary: identity, pricing, capabilities, limits
  - OpenRouter /api/v1/models   pricing/context cross-check
  - LiteLLM model cost map     pricing/capability cross-check

Artificial Analysis is intentionally NOT fetched here. Its free-tier data
requires attribution and redistribution in a data feed is covered by its
commercial license, so AA enrichment stays per-consumer behind the
consumer's own API key until licensing is settled.

Failure rule: if the primary source cannot be fetched or validated, the
builder exits nonzero and leaves any existing registry.json untouched, so
consumers keep the last good snapshot. Cross-check sources are optional:
their absence is recorded in the output, never fatal.
"""

import argparse
import hashlib
import json
import statistics
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = "1.0"

SOURCES = {
    "models_dev": {
        "url": "https://models.dev/api.json",
        "required": True,
        "license": "Open-source dataset (models.dev). Attribution in README.",
    },
    "openrouter": {
        "url": "https://openrouter.ai/api/v1/models",
        "required": False,
        "license": "Public catalog API. Pricing/context cross-check only.",
    },
    "litellm": {
        "url": "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json",
        "required": False,
        "license": "Open-source cost map (LiteLLM). Pricing cross-check only.",
    },
}


def fetch_json(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "model-registry-builder/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def normalize_id(value):
    return str(value).strip().lower().replace(".", "-").replace("_", "-")


def median_or_none(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    return round(statistics.median(vals), 6) if vals else None


def min_or_none(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    return min(vals) if vals else None


def max_or_none(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    return max(vals) if vals else None


def cost_tier(blended_per_1m):
    """Relative cost tier from blended price (USD per 1M tokens, 75/25 in/out)."""
    if blended_per_1m is None:
        return None
    if blended_per_1m <= 0:
        return "free"
    if blended_per_1m < 0.5:
        return "very-low"
    if blended_per_1m < 2:
        return "low"
    if blended_per_1m < 8:
        return "medium"
    if blended_per_1m < 25:
        return "high"
    return "very-high"


def build_models(models_dev, openrouter, litellm):
    # Cross-check indexes, keyed by normalized model id.
    or_index = {}
    if isinstance(openrouter, dict):
        for entry in openrouter.get("data", []):
            pricing = entry.get("pricing") or {}
            try:
                or_index[normalize_id(entry.get("id", ""))] = {
                    "inputPer1M": round(float(pricing["prompt"]) * 1_000_000, 6),
                    "outputPer1M": round(float(pricing["completion"]) * 1_000_000, 6),
                    "context": entry.get("context_length"),
                }
            except (KeyError, TypeError, ValueError):
                continue

    litellm_index = {}
    if isinstance(litellm, dict):
        for key, entry in litellm.items():
            if not isinstance(entry, dict):
                continue
            inp, out = entry.get("input_cost_per_token"), entry.get("output_cost_per_token")
            if isinstance(inp, (int, float)) and isinstance(out, (int, float)):
                litellm_index[normalize_id(key)] = {
                    "inputPer1M": round(inp * 1_000_000, 6),
                    "outputPer1M": round(out * 1_000_000, 6),
                    "context": entry.get("max_input_tokens"),
                }

    grouped = defaultdict(list)
    for provider_id, provider in models_dev.items():
        if not isinstance(provider, dict):
            continue
        for model_id, model in (provider.get("models") or {}).items():
            if not isinstance(model, dict):
                continue
            canonical = model.get("canonical_model_id") or f"{provider_id}/{model_id}"
            grouped[canonical].append((provider_id, provider.get("name") or provider_id, model_id, model))

    models = []
    for canonical in sorted(grouped):
        offerings = grouped[canonical]
        # Representative: prefer the origin provider (canonical prefix), else first.
        origin = canonical.split("/", 1)[0]
        rep = next((o for o in offerings if o[0] == origin), offerings[0])
        rep_model = rep[3]

        inputs = [(o[3].get("cost") or {}).get("input") for o in offerings]
        outputs = [(o[3].get("cost") or {}).get("output") for o in offerings]
        cache_reads = [(o[3].get("cost") or {}).get("cache_read") for o in offerings]
        cache_writes = [(o[3].get("cost") or {}).get("cache_write") for o in offerings]
        contexts = [(o[3].get("limit") or {}).get("context") for o in offerings]
        max_outputs = [(o[3].get("limit") or {}).get("output") for o in offerings]

        med_in, med_out = median_or_none(inputs), median_or_none(outputs)
        blended = None
        if med_in is not None and med_out is not None:
            blended = round(0.75 * med_in + 0.25 * med_out, 6)

        def any_flag(field):
            return any(o[3].get(field) is True for o in offerings)

        input_modalities = sorted({m for o in offerings for m in ((o[3].get("modalities") or {}).get("input") or [])})
        output_modalities = sorted({m for o in offerings for m in ((o[3].get("modalities") or {}).get("output") or [])})
        effort_values = sorted({
            v
            for o in offerings
            for opt in (o[3].get("reasoning_options") or [])
            if isinstance(opt, dict) and opt.get("type") == "effort"
            for v in (opt.get("values") or [])
        })

        cross_checks = {}
        norm = normalize_id(canonical)
        if norm in or_index:
            cross_checks["openrouter"] = or_index[norm]
        # LiteLLM keys are provider-prefixed in several shapes; try a few.
        for candidate in (norm, normalize_id(canonical.split("/", 1)[-1])):
            if candidate in litellm_index:
                cross_checks["litellm"] = litellm_index[candidate]
                break

        models.append({
            "id": canonical,
            "name": rep_model.get("name") or canonical,
            "family": rep_model.get("family"),
            "description": rep_model.get("description"),
            "releaseDate": rep_model.get("release_date"),
            "lastUpdated": rep_model.get("last_updated"),
            "status": rep_model.get("status"),
            "openWeights": rep_model.get("open_weights"),
            "providerCount": len({o[0] for o in offerings}),
            "providers": sorted({o[0] for o in offerings}),
            "pricing": {
                "currency": "USD",
                "per": "1M tokens",
                "inputMedian": med_in,
                "outputMedian": med_out,
                "inputMin": min_or_none(inputs),
                "outputMin": min_or_none(outputs),
                "cacheReadMedian": median_or_none(cache_reads),
                "cacheWriteMedian": median_or_none(cache_writes),
                "blendedMedian": blended,
            },
            "limits": {
                "contextMax": max_or_none(contexts),
                "outputMax": max_or_none(max_outputs),
            },
            "capabilities": {
                "reasoning": any_flag("reasoning"),
                "toolCall": any_flag("tool_call"),
                "structuredOutput": any_flag("structured_output"),
                "attachment": any_flag("attachment"),
                "effortValues": effort_values,
            },
            "modalities": {"input": input_modalities, "output": output_modalities},
            "fit": {
                "costTier": cost_tier(blended),
                # Capability tier needs benchmark data. Artificial Analysis
                # enrichment is per-consumer until redistribution licensing
                # is settled, so this stays null rather than guessed.
                "capabilityTier": None,
                "capabilitySource": None,
            },
            "crossChecks": cross_checks,
            "provenance": {
                "identity": "models_dev",
                "pricing": "models_dev median across providers",
                "capabilities": "models_dev",
            },
        })
    return models


def validate(models):
    if len(models) < 100:
        raise ValueError(f"only {len(models)} models built; refusing to publish")
    ids = [m["id"] for m in models]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate canonical model ids")
    for m in models:
        if not m["id"] or not m["name"]:
            raise ValueError(f"model missing id/name: {m!r:.200}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="registry.json")
    parser.add_argument("--source-dir", help="Read source JSON files from this directory instead of fetching (for tests).")
    args = parser.parse_args(argv)

    fetched_at = datetime.now(timezone.utc).isoformat()
    source_status = {}
    payloads = {}
    for name, spec in SOURCES.items():
        try:
            if args.source_dir:
                payloads[name] = json.loads((Path(args.source_dir) / f"{name}.json").read_text())
            else:
                payloads[name] = fetch_json(spec["url"])
            source_status[name] = {"url": spec["url"], "status": "ok", "fetchedAt": fetched_at, "license": spec["license"]}
        except Exception as exc:  # noqa: BLE001 - recorded, then required check below
            source_status[name] = {"url": spec["url"], "status": f"error: {exc}", "fetchedAt": fetched_at, "license": spec["license"]}
            if spec["required"]:
                print(f"required source {name} failed: {exc}; leaving existing registry untouched", file=sys.stderr)
                return 1

    models = build_models(payloads["models_dev"], payloads.get("openrouter"), payloads.get("litellm"))
    validate(models)

    registry = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": fetched_at,
        "modelCount": len(models),
        "sources": source_status,
        "notes": [
            "Pricing is USD per 1M tokens, median across providers in models.dev.",
            "capabilityTier is null until a licensed benchmark source is added; consumers must not guess fit for unknown capability.",
            "Local owner overrides in consumers always win over registry values.",
        ],
        "models": models,
    }

    out = Path(args.out)
    text = json.dumps(registry, indent=1, sort_keys=False) + "\n"
    out.write_text(text)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    Path(str(out) + ".sha256").write_text(f"{digest}  {out.name}\n")
    print(f"wrote {out} with {len(models)} models, sha256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
