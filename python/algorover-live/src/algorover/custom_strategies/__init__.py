"""Custom strategies: a user's own local copies of installed strategies (ADR 0016).

A custom strategy has an editable draft and a list of revisions. Every committed revision
is an ordinary installed package ``strategies/custom_<id>_r<N>/`` with the local marker
``{"source": "custom", "slug": "custom-<id>-r<N>", "version": "0.0.<N>"}``, so the existing
configuration, backtest and trading paths run it unchanged. Nothing here leaves the
machine and nothing here imports strategy code or NautilusTrader: loading the code is the
inspection subprocess's job (``python -m algorover.inspect check-package``).
"""
