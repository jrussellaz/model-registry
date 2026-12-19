# Model Registry

A normalized, versioned JSON registry of AI models: identity, pricing,
capabilities, limits, and modalities, combined from public sources and
rebuilt daily. Consumers load one stable file instead of calling every
provider API themselves.

## Consume it

```
https://raw.githubusercontent.com/jrussellaz/model-registry/main/registry.json
https://raw.githubusercontent.com/jrussellaz/model-registry/main/registry.json.sha256
```

Consumer rules:

1. Bundle a fallback snapshot. Never depend on a live fetch to start.
2. Validate `schemaVersion` and the SHA-256 checksum before trusting a refresh.
3. Keep working offline on the last good copy. Show staleness from `generatedAt`.
4. Local owner overrides always win over registry values.
5. `fit.capabilityTier` comes from LMArena agent scores where matched and
   is `null` otherwise. Do not guess capability fit for a null tier.

## Schema (version 1.1)

Top level: `schemaVersion`, `generatedAt`, `modelCount`, `sources`
(per-source URL, status, fetched-at, license note), `notes`, `models`.

Each model: canonical `id` (for example `anthropic/claude-opus-5-5`),
`name`, `family`, `releaseDate`, `status`, `openWeights`,
`providerCount`, `providers`, `pricing` (USD per 1M tokens, median and
minimum across providers, plus blended 75/25 median), `limits`
(max context and output), `capabilities` (reasoning, tool call,
structured output, attachment, effort values), `modalities`,
`fit` (`costTier` derived from blended price; `capabilityTier` and
`capabilityPercentile` derived from LMArena agent scores where matched,
null otherwise), `arena` (matched LMArena scores by subset, category, and
effort, with confidence bounds, counts, rank, and publish date),
`crossChecks` (OpenRouter and LiteLLM pricing where matched), and
`provenance`.

Breaking schema changes ship as a new `schemaVersion`, never as a silent
format change under existing consumers.

## Sources

- **models.dev** (`https://models.dev/api.json`) is the primary source for
  identity, pricing, capabilities, and limits. Open-source dataset by the
  SST/OpenCode team; this registry attributes it here and in every output.
- **OpenRouter** (`https://openrouter.ai/api/v1/models`) is a pricing and
  context cross-check.
- **LiteLLM cost map** is a pricing cross-check.
- **LMArena / Arena leaderboard dataset**
  (`lmarena-ai/leaderboard-dataset` on Hugging Face) supplies capability
  scores under CC-BY-4.0, with attribution and change notes in
  DATA_LICENSE.md. Only the latest split and the agent_capability,
  text_style_control (overall, coding), and webdev subsets are used.
- **Artificial Analysis** is intentionally not included. Its free-tier
  data requires attribution and redistribution in a data feed is covered by
  its commercial license, so AA enrichment stays per-consumer behind the
  consumer's own API key.

## Build

```
python3 src/build_registry.py --out registry.json
python3 tests/test_build_registry.py
```

A GitHub Actions workflow rebuilds and commits `registry.json` daily.
If the primary source fails or validation refuses the output, the build
exits nonzero and the last good snapshot stays published. A broken
provider breaks this repo's build, never a consumer.

## License

Builder code and registry schema: MIT. LMArena capability data: CC-BY-4.0,
see DATA_LICENSE.md. Other model data belongs to its sources; see
per-source notes above and in `registry.json`.
