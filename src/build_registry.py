#!/usr/bin/env python3
"""Build registry.json from public model data sources.

Sources (public, no key required):
  - models.dev api.json        primary: identity, pricing, capabilities, limits
  - OpenRouter /api/v1/models   pricing/context cross-check
  - LiteLLM model cost map     pricing/capability cross-check
  - LMArena leaderboard dataset (CC-BY-4.0)  capability scores, attributed

Artificial Analysis is intentionally NOT fetched here. Its free-tier data
requires attribution and redistribution in a data feed is covered by its
commercial license, so AA enrichment stays per-consumer behind the
consumer's own API key until licensing is settled.

Failure rule: if the primary source cannot be fetched or validated, the
builder exits nonzero and leaves any existing registry.json untouched, so
consumers keep the last good snapshot. If an optional source fails, its last
good data is carried forward from the previous registry and its status is
marked stale with the date that data was fetched.
"""

import argparse
import re
import urllib.parse
import hashlib
import json
import statistics
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = "1.2"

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
    "lmarena": {
        "url": "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset",
        "required": False,
        "license": "CC-BY-4.0. Capability scores adapted from LMArena / Arena leaderboard dataset; see DATA_LICENSE.md for attribution and changes.",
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


ARENA_SUBSETS = [
    # (config, categories kept, score field, ci fields, count field)
    ("agent_capability", {"overall"}, "index_score", ("index_score_ci_lower", "index_score_ci_upper"), "session_count"),
    ("text_style_control", {"overall", "coding"}, "rating", ("rating_lower", "rating_upper"), "vote_count"),
    ("webdev", {"overall"}, "rating", ("rating_lower", "rating_upper"), "vote_count"),
]

ORG_ALIASES = {
    "google": {"google"},
    "anthropic": {"anthropic"},
    "openai": {"openai"},
    "xai": {"xai", "x-ai"},
    "meta": {"meta", "meta-llama"},
    "deepseek": {"deepseek"},
    "moonshot": {"moonshotai", "moonshot"},
    "alibaba": {"alibaba", "qwen"},
    "zhipu": {"zhipuai", "z-ai", "zhipu"},
    "mistral": {"mistralai", "mistral"},
}


def compact(value):
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())


def split_effort(model_name):
    m = re.match(r"^(.*?)\s*\(([^()]*)\)\s*$", str(model_name))
    if m and m.group(2).strip().lower() in {"low", "medium", "high", "xhigh", "max", "minimal", "none", "thinking", "no thinking"}:
        return m.group(1).strip(), m.group(2).strip().lower()
    return str(model_name).strip(), None


def fetch_lmarena():
    rows = []
    for config, categories, score_field, ci_fields, count_field in ARENA_SUBSETS:
        offset = 0
        while True:
            where = " OR ".join(f'"category"=\'{c}\'' for c in sorted(categories))
            query = urllib.parse.urlencode({
                "dataset": "lmarena-ai/leaderboard-dataset",
                "config": config,
                "split": "latest",
                "where": where,
                "offset": offset,
                "length": 100,
            })
            page = fetch_json(f"https://datasets-server.huggingface.co/filter?{query}", timeout=120)
            page_rows = [entry["row"] for entry in page.get("rows", [])]
            for row in page_rows:
                if row.get("category") not in categories:
                    continue
                name, effort = split_effort(row.get("model_name", ""))
                rows.append({
                    "subset": config,
                    "category": row.get("category"),
                    "modelName": name,
                    "arenaModelName": row.get("model_name"),
                    "organization": row.get("organization"),
                    "effort": effort,
                    "score": row.get(score_field),
                    "scoreLower": row.get(ci_fields[0]),
                    "scoreUpper": row.get(ci_fields[1]),
                    "count": row.get(count_field),
                    "rank": row.get("rank"),
                    "publishDate": row.get("leaderboard_publish_date"),
                })
            offset += len(page_rows)
            if not page_rows or offset >= page.get("num_rows_total", 0):
                break
    if len(rows) < 50:
        raise ValueError(f"only {len(rows)} LMArena rows fetched")
    return rows


def attach_arena(models, arena_rows):
    """Match Arena display names to canonical models; ambiguous matches are skipped."""
    index = defaultdict(set)
    by_id = {}
    for model in models:
        by_id[model["id"]] = model
        index[compact(model["name"])].add(model["id"])
        index[compact(model["id"].split("/", 1)[-1])].add(model["id"])
    matched = 0
    for row in arena_rows or []:
        candidates = index.get(compact(row["modelName"]), set())
        org = str(row.get("organization") or "").lower()
        allowed = ORG_ALIASES.get(org)
        if allowed:
            narrowed = {c for c in candidates if c.split("/", 1)[0].lower() in allowed}
            if narrowed:
                candidates = narrowed
        if len(candidates) != 1:
            continue
        model = by_id[next(iter(candidates))]
        arena = model.setdefault("arena", {"source": "lmarena", "license": "CC-BY-4.0", "scores": []})
        arena["scores"].append(row)
        matched += 1
    # Capability tier from agent_capability overall percentile across matched models.
    agent_scores = []
    for model in models:
        scores = [s for s in model.get("arena", {}).get("scores", [])
                  if s["subset"] == "agent_capability" and s["category"] == "overall" and isinstance(s["score"], (int, float))]
        if scores:
            best = max(scores, key=lambda s: s["score"])
            model["_agent_best"] = best
            agent_scores.append(best["score"])
    agent_scores.sort()
    for model in models:
        best = model.pop("_agent_best", None)
        if best and agent_scores:
            pct = sum(1 for v in agent_scores if v <= best["score"]) / len(agent_scores)
            tier = "frontier" if pct >= 0.9 else "high" if pct >= 0.7 else "medium" if pct >= 0.4 else "low"
            model["fit"]["capabilityTier"] = tier
            model["fit"]["capabilitySource"] = "lmarena agent_capability overall (CC-BY-4.0)"
            model["fit"]["capabilityPercentile"] = round(pct, 3)
    return matched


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
                # Filled from LMArena agent_capability when matched;
                # otherwise null rather than guessed.
                "capabilityTier": None,
                "capabilitySource": None,
                # True only when a curated promotion (promotions.json)
                # names a free offer; median pricing alone never sets it.
                "hasFreeTier": False,
            },
            "crossChecks": cross_checks,
            "provenance": {
                "identity": "models_dev",
                "pricing": "models_dev median across providers",
                "capabilities": "models_dev",
            },
        })
    return models


def attach_promotions(models, promotions, today=None):
    """Attach curated free-tier/promotion notes from promotions.json.

    Median pricing hides free offers from a single provider, so a picker
    reading only pricing sees a cheap model instead of a free one. Entries
    are owner-curated, dated, and dropped once expired. Capability tiers
    are never touched: a free model with no arena score stays unknown.
    Returns the number of promotions attached.
    """
    today = today or datetime.now(timezone.utc).date().isoformat()
    by_id = {m["id"]: m for m in models}
    attached = 0
    for promo in promotions or []:
        model_id = promo.get("modelId")
        if not model_id or not promo.get("provider") or not promo.get("note"):
            raise ValueError(f"promotion missing modelId/provider/note: {promo!r:.200}")
        if promo.get("expiresAt") and promo["expiresAt"] < today:
            continue
        model = by_id.get(model_id)
        if model is None:
            continue
        model.setdefault("promotions", []).append({
            "provider": promo["provider"],
            "kind": promo.get("kind") or "promotion",
            "note": promo["note"],
            "observedAt": promo.get("observedAt"),
            "expiresAt": promo.get("expiresAt"),
            "source": promo.get("source"),
        })
        model["fit"]["hasFreeTier"] = True
        attached += 1
    return attached


def carry_forward(name, models, previous, status):
    """Reuse a failed optional source's data from the previous registry, marked stale."""
    old = {m["id"]: m for m in previous.get("models", [])}
    if name == "lmarena":
        rows = [row for m in old.values() for row in m.get("arena", {}).get("scores", [])]
        kept = attach_arena(models, rows) if rows else 0
    else:
        kept = 0
        for model in models:
            value = old.get(model["id"], {}).get("crossChecks", {}).get(name)
            if value:
                model["crossChecks"][name] = value
                kept += 1
    if not kept:
        return
    before = previous.get("sources", {}).get(name, {})
    status["lastError"] = status["status"].removeprefix("error: ")
    status["lastAttemptAt"] = status["fetchedAt"]
    status["fetchedAt"] = before.get("fetchedAt") or previous.get("generatedAt")
    status["status"] = "stale"
    status["rowsCarried"] = kept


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
    parser.add_argument("--previous", help="Registry to carry failed sources forward from (default: --out).")
    args = parser.parse_args(argv)
    previous_path = Path(args.previous or args.out)
    previous = json.loads(previous_path.read_text(encoding="utf-8")) if previous_path.exists() else {}

    fetched_at = datetime.now(timezone.utc).isoformat()
    source_status = {}
    payloads = {}
    for name, spec in SOURCES.items():
        try:
            if args.source_dir:
                payloads[name] = json.loads((Path(args.source_dir) / f"{name}.json").read_text(encoding="utf-8"))
            elif name == "lmarena":
                payloads[name] = fetch_lmarena()
            else:
                payloads[name] = fetch_json(spec["url"])
            source_status[name] = {"url": spec["url"], "status": "ok", "fetchedAt": fetched_at, "license": spec["license"]}
        except Exception as exc:  # noqa: BLE001 - recorded, then required check below
            source_status[name] = {"url": spec["url"], "status": f"error: {exc}", "fetchedAt": fetched_at, "license": spec["license"]}
            if spec["required"]:
                print(f"required source {name} failed: {exc}; leaving existing registry untouched", file=sys.stderr)
                return 1

    models = build_models(payloads["models_dev"], payloads.get("openrouter"), payloads.get("litellm"))
    arena_matched = attach_arena(models, payloads.get("lmarena"))
    if arena_matched == 0 and source_status["lmarena"]["status"] == "ok":
        source_status["lmarena"]["status"] = "error: no rows matched any model"
    for name, status in source_status.items():
        if status["status"] != "ok" and not SOURCES[name]["required"]:
            carry_forward(name, models, previous, status)
    promotions_path = Path(__file__).resolve().parent.parent / "promotions.json"
    promotions = []
    if promotions_path.exists():
        promotions = json.loads(promotions_path.read_text(encoding="utf-8")).get("promotions") or []
    promotions_attached = attach_promotions(models, promotions)
    if "lmarena" in source_status and source_status["lmarena"]["status"] == "ok":
        source_status["lmarena"]["rowsFetched"] = len(payloads.get("lmarena") or [])
        source_status["lmarena"]["rowsMatched"] = arena_matched
    validate(models)

    registry = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": fetched_at,
        "modelCount": len(models),
        "sources": source_status,
        "notes": [
            "Pricing is USD per 1M tokens, median across providers in models.dev.",
            "Capability scores adapted from LMArena / Arena leaderboard dataset (lmarena-ai/leaderboard-dataset) under CC-BY-4.0; changes: latest split only, selected subsets/categories, model names matched to canonical ids, effort parsed from display names, capability tier derived from agent_capability percentile. See DATA_LICENSE.md.",
            "capabilityTier is null for models with no matched LMArena agent score; consumers must not guess fit for unknown capability.",
            "Local owner overrides in consumers always win over registry values.",
            "promotions are owner-curated free-tier/promotion notes (promotions.json) with observed dates; median pricing does not reflect them and terms can change or expire. fit.hasFreeTier is true only where a promotion names a free offer.",
        ],
        "models": models,
    }

    out = Path(args.out)
    text = json.dumps(registry, indent=1, sort_keys=False) + "\n"
    out.write_text(text, encoding="utf-8", newline="\n")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    Path(str(out) + ".sha256").write_text(f"{digest}  {out.name}\n", encoding="utf-8", newline="\n")
    print(f"wrote {out} with {len(models)} models, {promotions_attached} promotions, sha256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
