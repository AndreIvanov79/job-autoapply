# Plugins

Put your own extensions here (or in `../private/`): each plugin is a folder with an `__init__.py` that defines
`register(hooks, cfg)`. Both folders are git-ignored, so your plugins never end up in the public repository.
`AUTOAPPLY_PLUGINS` in `.env` can also list extra paths or importable module names (comma-separated);
`AUTOAPPLY_PLUGINS=off` disables all plugins.

```python
# plugins/my_search/__init__.py
PLUGIN_NAME = "my_search"

async def my_search(finder, query):
    """Return [{"title", "url", "snippet"}] for a web search query (use an API whose terms allow it)."""
    ...

def register(hooks, cfg):
    hooks.search_providers["my_search"] = my_search        # an extra provider for the original-posting search
    # hooks.model_finder = async (finder, text, title) -> dict | None   — replaces the background search-model step
    # hooks.model_request_params.append(fn)  — fn(api_base, force_search) -> extra request body for the search model
    # hooks.source_kinds["mykind"] = MySource  — a new SOURCES kind (subclass autoapply.sources.base.Source)
    # hooks.checks.append(lambda core: ["my_search: ok"])     — lines for ./run.sh check
    # hooks.search_when_paywalled = True  — also search when a source keeps contacts behind a paywall
```

Hooks are described in `autoapply/plugins.py`. A plugin runs with the bot's permissions: install only code you
trust, and make sure that what it does is allowed by the terms of the sites it touches — the public code
deliberately uses official APIs and feeds only and respects paywalls.

Translations: `from autoapply.i18n import add_translations; add_translations("ru", {"English text": "Русский"})`.
