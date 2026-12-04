# Thurayya AI Code Quality

Shared free hybrid AI Code Quality reviewer and Unity engineering rubric for **Thurayya Studio** repositories.

## What's Inside
- `rubric.md` — Generic Unity + software engineering rubric covering classic programming books (*Clean Code*, *Refactoring*, GoF *Design Patterns*, *Game Programming Patterns*, SOLID), Unity C# patterns, and Unity Prefab & Scene YAML integrity.
- `review.py` — Zero-dependency Python 3 script that automatically loads your repo's own `ARCHITECTURE.md` / `AGENTS.md` at runtime, runs deterministic Unity asset/rule pre-checks, and runs a **4-tier Hybrid AI review** (automatic fallback):
  1. **Google Gemini API** (`GEMINI_API_KEY`, free tier: `gemini-2.5-flash` -> `gemini-2.5-flash-lite`)
  2. **OpenRouter** (`OPENROUTER_API_KEY`, `openrouter/free` + live `:free` discovery)
  3. **Groq** (`GROQ_API_KEY`, free tier: `llama-3.3-70b-versatile` -> `llama-3.1-8b-instant`)
  4. **Generic OpenAI-Compatible Endpoint** (`AI_API_BASE_URL` + `AI_API_KEY` + `AI_MODEL`, e.g. Microsoft Foundry, Mistral, DeepSeek)

> **Note:** GitHub Models (`models.github.ai`) was retired on July 30, 2026 and has been removed. Configure at least one free API key secret above to enable AI Deep Review (deterministic Unity checks always run even with zero keys).

## Usage in Any Repository

Add `.github/workflows/ai-code-quality.yml` to your target repository (no extra token needed when this repo is public):

```yaml
name: AI Code Quality (Unity)

on:
  pull_request:
    types: [opened, synchronize, reopened]
    paths:
      - "Assets/**/*.cs"
      - "Assets/**/*.prefab"
      - "Assets/**/*.unity"
      - "Assets/**/*.asset"
      - "Assets/**/*.shader"
      - "Assets/**/*.meta"
  workflow_dispatch:
    inputs:
      target_path:
        description: "Optional file or folder path to audit (leave empty to review latest commit)"
        required: false
        default: ""
        type: string

permissions:
  contents: read
  pull-requests: write

jobs:
  code-quality:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with:
          fetch-depth: 0

      - name: Checkout Thurayya AI Code Quality
        uses: actions/checkout@v6
        with:
          repository: Thurayya-Studio/thurayya-ai-code-quality
          path: .ai-quality-tool

      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"

      - name: Run Hybrid AI Code Quality Review
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
          OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
          GROQ_API_KEY: ${{ secrets.GROQ_API_KEY }}
          AI_API_BASE_URL: ${{ secrets.AI_API_BASE_URL }}
          AI_API_KEY: ${{ secrets.AI_API_KEY }}
          AI_MODEL: ${{ secrets.AI_MODEL }}
          TARGET_PATH: ${{ inputs.target_path }}
        run: python3 .ai-quality-tool/review.py
```
