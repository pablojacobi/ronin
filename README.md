# Ronin

A Python assistant that turns a freelance job post into a scored opportunity and an editable proposal in Telegram.

[![Ronin evaluating a Django billing fix in Telegram](demo/Ronin-cover.png)](https://github.com/pablojacobi/ronin/raw/main/demo/Ronin-Telegram.mp4)

**[Watch the 28-second demo](https://github.com/pablojacobi/ronin/raw/main/demo/Ronin-Telegram.mp4)** · [Setup and operating guide in Spanish](GUIDE.es.md)

The recording uses a fictional job. It shows the manual review path in Telegram, including a change to the draft, a milestone split and a simulated submission. The demo uses local fixtures for the marketplace and the language model.

## Try the workflow without credentials

With Python 3.12+ and uv installed, run the integration test. It edits a draft, rejects a stale preview and confirms the new one exactly once. The test blocks network access.

```sh
uv sync --frozen
uv run pytest -q tests/test_demo.py::test_prepare_edit_confirm_without_network
uv run pytest -q
```

## Engineering decisions

- **Explainable scoring.** The model estimates fit, independence and effort. [Python](ronin/rubric.py) calculates rate, client history and competition against [configurable tables](config/rubric.yaml).
- **Editable proposals.** A change invalidates the previous confirmation. A single portfolio project can be selected on a manual card from an owner-managed list.
- **Duplicate protection.** [SQLite](ronin/db.py) records a claim before the external call. An uncertain result requires reconciliation instead of a blind retry.
- **Data handling.** Raw descriptions are encrypted and expire after 24 hours. Some derived information and proposals persist. Protect the entire database and keep credentials outside the checkout.

## Deployment boundary

This is a source snapshot with synthetic examples. The real service supports live actions, including automatic sends. Use demo mode for evaluation. Dry-run mode can still read from connected services. For live use, review the platform rules and require individual confirmation for Upwork submissions as described in [Upwork's MCP guidance](https://support.upwork.com/hc/en-us/articles/55446516654611-How-to-use-Upwork-with-AI-agents-through-MCP). Set `proposal.auto_send` explicitly to `false` for manual review. Never put real tokens in a tracked configuration file.
