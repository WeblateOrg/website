# Agents guidance for Weblate website

This file captures agent-specific guidance for working in the Weblate website codebase.

## Project overview

- This is a Django-based website.
- The primary stack is Python, Django, JavaScript, and HTML/CSS.
- Uses vaniall JavaScript without third-party dependencies.

## Code expectations

- Follow existing Django patterns and project conventions.
- Prefer the repository's configured Ruff-based formatting and linting rules.
- Prefer type hints and use `from __future__ import annotations` in Python
  modules.
- Use `TYPE_CHECKING` imports for type-only dependencies when that avoids
  runtime import cycles.
- Make locale-aware user-facing strings translatable using Django i18n helpers.
- Do not translate values before storing them in the database, such as error
  messages, because they may later be rendered in a different locale. Store a
  locale-independent value and translate it when rendering locale-aware output.
- Generated invoice PDF and XML documents are English-only. Keep their fixed
  document text in English without Django translation helpers or template tags.
- In locale-aware templates, use `{% translate %}` / `{% blocktranslate %}` for
  translatable text.
- Hosted Weblate updates `locale/django.pot` and the language-specific
  `django.po` files in separate translation commits. Leave catalog updates
  out of feature and bug-fix commits. When reviewing new strings, check
  the translation helpers in the source and templates. A missing catalog
  diff is expected.
- Preserve accessibility and the existing Bootstrap/jQuery-based frontend
  patterns.
- Write commit messages using the Conventional Commits format
  `<type>(<optional scope>): <description>`. Common types include `feat`,
  `fix`, `docs`, `refactor`, `test`, `ci`, and `chore`. Example:
  `fix(translations): handle empty component slug`. Include a concise commit
  body describing the motivation. Use the tracker-specific reference in the
  commit body for each resolved issue.
  - For GitHub, use `Fixes #123`.
  - For Sentry, use the short ID, as in `Fixes WEBLATE-3B89`. Omit the URL and
    numeric issue ID.
  - For HackerOne, use the report URL, as in
    `Fixes https://hackerone.com/reports/123456`.
- Include the GPL-3.0-or-later license header in new Python files.

## Testing and linting instructions

- Install the development dependencies first using `uv sync --dev`.
- After syncing, you can also activate it with `source .venv/bin/activate` or
  invoke tools using `uv run`.
- Prefer `uv run prek run --all-files` as the primary linting/formatting command
  because it runs the repository's configured pre-commit framework checks.
- `prek` is a third-party reimplementation of the `pre-commit` tool.
- End-to-end screenshots are used for visual comparison and must remain
  deterministic between test runs. Avoid runtime-dependent content such as
  current timestamps in captured screenshots.
- Use `pytest` to run the test suite: `uv run pytest weblate_web`.
- Use `pylint` to lint the Python code: `uv run pylint weblate_web/`
- Use `mypy` to type check the code: `uv run mypy weblate_web/`
- All mentioned linting tools MUST pass.

## Argos visual coverage

- Add important new visual states to
  [the Argos upload allowlist](.github/argos-screenshots.txt) when they cover a
  regression existing captures would miss. Prioritize critical user flows,
  distinct layouts (including mobile and RTL), and document pagination.
- Aim for about 40 uploads per website build because the screenshot allowance is
  shared with the main Weblate project. Prefer replacing a redundant or
  lower-value capture when adding one. If the list grows, explain the new
  coverage and the per-build increase in the pull request.
- Capture representative combinations of viewports, locales, and states. Keep
  broader coverage in Playwright assertions and use GitHub Actions artifacts
  for additional screenshots needed for debugging.
