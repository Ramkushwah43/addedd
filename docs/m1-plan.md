# M1 plan: foundation and Python core

This M1 plan is retained from the supplied project compilation as project context.

## Risks

1. A secret leaks through git, a log, an event, or an error message.
2. A crash or lost connection corrupts a saved file, or an old file cannot be opened after an upgrade.
3. A typo in a setting is ignored silently, or a bad live reload leaves the app half-configured.
4. Moving the data folder breaks things because a path was stored as absolute.
5. Odd text (Hindi, emoji, lone surrogates, pasted newlines, huge messages) breaks logging.
6. Observability code itself crashes the app (disk full, bad numbers).
7. Windows paths, UTF-8 consoles, and locked files cause failures.

## Assumptions

- One user, one process, one machine; any later server listens on loopback only.
- Python 3.12 or newer, Windows first.
- Timestamps are UTC.
- No LLM calls exist in M1, so cost is null.
- Settings are changed by editing a file; M1 has no settings UI.

## Completion criteria

- Offline tests pass from a clean checkout.
- Invalid settings name the key, value, and source.
- Moving the data folder and restarting continues to work.
- No secret appears in the repository, logs, or run events.
- `python -m assistant runs` provides useful run summaries.

