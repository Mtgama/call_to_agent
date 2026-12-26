# Contributing to Phone Agent

Thanks for helping improve Phone Agent!

## Development Setup

```bash
uv sync --extra dev
uv run pytest -v
```

## Guidelines

1. **Never commit secrets or personal data** (no `.env`, real phone numbers, Bluetooth MAC addresses, API keys, or local home paths). Use synthetic placeholders such as `+989120000001` and `AA:BB:CC:DD:EE:FF`.
2. **Keep it cross-platform:** Code under `src/phone_agent/` and `tests/` must pass on both Linux and Windows (`ubuntu-latest` and `windows-latest` in CI).
3. **Test first:** Add unit tests for every bug fix or new feature before opening a pull request.
