# ronin

Public source snapshot of a freelance assistant. Setup and the Spanish operating guide: `README.md` and `GUIDE.es.md`. This repo has no CI.

## Checks

Tests use fakes: no network, no Upwork, no Telegram, no SMTP, no real `claude`.

```sh
uv sync --frozen
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run pytest -q tests/test_demo.py::test_prepare_edit_confirm_without_network
```

## Rules

- Use demo mode to evaluate. Dry-run can still read connected services.
- Never put real tokens, OAuth files, `data.key`, a real `profile.md` or any `*.env` in the tree.
- For a live install, set `proposal.auto_send` explicitly and follow the platform rules linked from `README.md`.
- Logs and fixtures stay free of tokens and raw job text.
- Proposal text does not invent facts beyond the profile.
- Commits, PRs, issues and docs do not name which model or tool did the work. Naming a provider the product uses is fine.
- This is a public repo. Merge locally with the noreply identity and UTC dates, then push. `gh pr merge` and the GitHub web UI stamp the account's primary email.
