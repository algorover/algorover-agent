"""Account trading engine: the only writer of one trading account's trading state.

See docs/architecture/design/04 (state machines), 06 (journal), 07 (recovery) and 08 (risk).
Modules that are imported by the engine process only; nothing outside
``algorover.trading_engine`` may import them (import rules in design/13 section 5).
"""
