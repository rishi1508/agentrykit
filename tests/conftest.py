"""The suite's safety lives in suite_guard.py, a plugin: a conftest's own fixtures reach only the tests below it."""
pytest_plugins = ["suite_guard"]
