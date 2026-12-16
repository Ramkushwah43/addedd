# Shared project terms

| Term | Meaning |
|---|---|
| Run | One start-to-end piece of work with a unique ID. Later, each HTTP request can be a run. |
| Run ID | `YYYYMMDDTHHMMSSZ-xxxxxxxx`, naming the folder for one run. |
| Event | One JSON line in `events.jsonl`: timestamp, kind, name, status, duration, cost, and attributes. |
| Span | A timed block of code that records one event when it ends. |
| Status | `ok`, `error`, or `running`. |
| Data folder | User-chosen folder holding logs, runs, database, and files. |
| Layout marker | `layout.json` proving that a data folder belongs to the app. |
| Live setting | A setting that can change without restart, such as log level or request timeout. |
| Restart-only setting | A setting read at startup, such as data directory, host, port, or secrets. |
| Secret | A key or token allowed only in `.env` or the environment; never logged or stored. |
