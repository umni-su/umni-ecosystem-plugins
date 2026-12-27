# AGENTS.md

Plugin repository for the UMNI smart-home ecosystem. Plugin structure and
release flow are described in `README.md`. Russian is used in comments and docs.

## Localization

- Every user-facing string in plugin code (config field titles/descriptions,
  sensor names, error/warning messages, log messages) must go through `_()` or
  `translate()` from `umni_plugin_sdk` with an English source string.
- Do not leave Russian literals or hardcoded untranslated user-facing strings
  in Python code. Russian comments and documentation are fine.
- Plugin catalogs live in `plugins/<plugin_id>/l10n/<lang>/LC_MESSAGES/messages.po`
  (at least `ru` and `en`) with compiled `.mo` files committed alongside them.
- After adding or changing `_()` strings, run from the plugin directory:

  ```bash
  pybabel extract -o l10n/templates/messages.pot .
  pybabel update -i l10n/templates/messages.pot -d l10n -D messages
  pybabel compile -d l10n -D messages
  ```

- Fill new `msgstr` entries in every catalog before committing; do not leave
  new strings empty or fuzzy.
- **Encoding on Windows/PowerShell:** never pass Cyrillic through PowerShell
  stdin into Python and never write `.po` files with `>`/`Out-File` — Windows
  PowerShell 5.1 re-encodes the text (cp1251/ASCII) and the catalog silently
  ends up with literal `??????`, which still compiles to `.mo` and shows as
  question marks in the UI. Generate/patch catalogs and helper scripts as UTF-8
  files (editor or write tool), run scripts from files, and verify the `.po`
  contains real Cyrillic (assert Cyrillic characters / no `???` in `msgstr`)
  before running `pybabel compile`.

## Local development copy

- For local development/testing, copy a plugin from this repo into the backend's
  gitignored `plugins/custom/<plugin_id>` directory (e.g.
  `plugins/xiaomi_miio` -> `umni-ecosystem-backend/plugins/custom/xiaomi_miio`).
  This backend copy is a development copy only, not the source of truth.
- Sync it after plugin changes and restart the plugin/backend so the worker
  picks up new code, requirements and compiled `.mo` catalogs.
