# Data license and attribution

Builder code and the registry schema are MIT licensed (see README).

Capability scores in `registry.json` under each model's `arena` field, and
the derived `fit.capabilityTier`, are adapted from the **LMArena / Arena
leaderboard dataset** (`lmarena-ai/leaderboard-dataset` on Hugging Face,
https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset), licensed
under **Creative Commons Attribution 4.0 International (CC-BY-4.0)**,
https://creativecommons.org/licenses/by/4.0/.

Changes made to the LMArena data:

- Only the `latest` split is used.
- Only these subsets and categories are kept: `agent_capability` overall,
  `text_style_control` overall and coding, and `webdev` overall.
- Arena display names are matched to canonical model ids from models.dev;
  ambiguous matches are dropped.
- Effort labels are parsed out of Arena display names, for example
  "Claude Opus 5.5 (Max)" becomes model "Claude Opus 5.5", effort "max".
- `fit.capabilityTier` and `fit.capabilityPercentile` are derived from the
  `agent_capability` overall score percentile across matched models.

No endorsement by LMArena / Arena is implied. Model names belong to their
respective owners.

Other sources: models.dev (open-source dataset, attributed in README),
OpenRouter public catalog API, and the LiteLLM open-source cost map, used
for identity, pricing, and cross-checks as described in README.
