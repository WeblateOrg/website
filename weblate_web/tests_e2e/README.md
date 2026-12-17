# End-to-End Tests

This directory contains end-to-end (E2E) tests for the Weblate website using [Playwright](https://playwright.dev/).

## Overview

The E2E tests cover full user flows including:

- New user visiting the website
- Navigating through key pages (hosting, features, support, donate)
- Purchasing services/subscriptions

## Prerequisites

Before running the E2E tests, you need to:

1. Install all dependencies:

   ```bash
   uv sync --dev
   ```

1. Install the pinned axe-core test dependency using Node.js and npm:

   ```bash
   npm ci --ignore-scripts
   ```

1. Install Playwright browsers:

   ```bash
   uv run playwright install chromium
   ```

1. Install PDF screenshot tooling:

   ```bash
   sudo apt-get install poppler-utils
   ```

1. Set up the database and static files:

   ```bash
   uv run ./manage.py migrate
   uv run ./manage.py sync_packages
   uv run ./manage.py collectstatic --noinput
   ```

1. Compile translation files (optional):

   ```bash
   uv run ./scripts/generate-locales
   ```

## Running Tests

### Run all E2E tests

```bash
uv run pytest weblate_web/tests_e2e/
```

### Accessibility checks

```bash
uv run pytest weblate_web/tests_e2e/ -m accessibility
```

These tests inject a local copy of axe-core into rendered public, account, and
checkout pages. They check WCAG 2.2 A and AA rules, a single main landmark, and
landmark coverage. The checkout tests use the debug payment backend.

Call `assert_accessibility(page, state)` after the expected content is visible
and mark the test with `@pytest.mark.accessibility`. Failures identify the
state, rule, affected element, and suggested fix. Use `--log-cli-level=INFO`
to see checks requiring manual review. Also check keyboard navigation, focus
visibility, and text over background images manually.

### Run specific test file

```bash
uv run pytest weblate_web/tests_e2e/test_navigation.py
```

### Run specific test

```bash
uv run pytest weblate_web/tests_e2e/test_navigation.py::TestWebsiteNavigation::test_new_user_visits_homepage
```

### Run tests with visible browser (headed mode)

```bash
uv run pytest weblate_web/tests_e2e/ --headed
```

### Run tests with different browsers

```bash
# Chromium (default)
uv run pytest weblate_web/tests_e2e/ --browser chromium

# Firefox
uv run pytest weblate_web/tests_e2e/ --browser firefox

# WebKit
uv run pytest weblate_web/tests_e2e/ --browser webkit
```

### Run tests with video recording

```bash
uv run pytest weblate_web/tests_e2e/ --video=on
```

### Run tests with screenshots on failure

```bash
uv run pytest weblate_web/tests_e2e/ --screenshot=only-on-failure
```

## Test Structure

```text
weblate_web/tests_e2e/
├── __init__.py
├── conftest.py           # Pytest fixtures and configuration
├── test_navigation.py    # Tests for basic website navigation
└── test_purchase.py      # Tests for purchasing services
```

## Configuration

The tests use the following configuration:

- **Headless mode**: Tests run in headless mode by default (can be changed with `--headed`)
- **Browser**: Chromium is used by default
- **Timeout**: 30 seconds default timeout for page operations
- **Database**: Tests use Django's test database with `pytest-django`

## CI/CD

E2E tests run automatically in CI on every push and pull request. See `.github/workflows/e2e.yml` for the CI configuration.

## Troubleshooting

### Tests fail with "SynchronousOnlyOperation" error

Make sure the `DJANGO_ALLOW_ASYNC_UNSAFE` environment variable is set:

```bash
export DJANGO_ALLOW_ASYNC_UNSAFE=true
uv run pytest weblate_web/tests_e2e/
```

### Tests fail to connect to live server

The tests use Django's `live_server` fixture which starts a test server automatically. Make sure port 8000+ is available.

### Browser not installed

If you get an error about missing browser, run:

```bash
uv run playwright install chromium
```

## Writing New Tests

When adding new E2E tests:

1. Create a new test file in `weblate_web/tests_e2e/` following the naming convention `test_*.py`
1. Use the `live_server` fixture to get the URL of the test server
1. Use the `page` fixture from pytest-playwright for browser interaction
1. Mark tests with `@pytest.mark.django_db` if they require database access
1. Follow the existing test structure and patterns

Example:

```python
import pytest
from playwright.sync_api import Page

pytestmark = pytest.mark.django_db


class TestMyFeature:
    def test_something(self, page: Page, live_server):
        page.goto(f"{live_server.url}/en/")
        # ... test code ...
```

## References

- [Playwright Documentation](https://playwright.dev/python/)
- [pytest-playwright Documentation](https://playwright.dev/python/docs/test-runners)
- [pytest-django Documentation](https://pytest-django.readthedocs.io/)
