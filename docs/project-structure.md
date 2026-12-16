# Project folder structure

This is the combined M2 + M3 tree. It preserves the supplied `src/assistant`
layout; M3 extends it with `api` and `services` packages.

```text
Local Desktop Assistant/
├── .github/
├── .env.example
├── .gitignore
├── alembic.ini
├── alembic/
│   ├── env.py
│   └── versions/
│       ├── 0001_m2_data_layer.py
│       ├── 0002_m3_api_support.py
│       └── 0003_m4_jobs_and_uploads.py
├── docs/
│   ├── gap-log.md
│   ├── m1-plan.md
│   ├── m2-design.md
│   ├── m2-plan.md
│   ├── m3-design.md
│   ├── m3-plan.md
│   ├── m4-design.md
│   ├── m4-plan.md
│   ├── project-structure.md
│   └── terms.md
├── scripts/
│   ├── demo_m2_data_layer.py
│   └── import_seed_m2.py
├── src/
│   └── assistant/
│       ├── __init__.py
│       ├── api/
│       │   ├── __init__.py
│       │   ├── __main__.py
│       │   ├── app.py
│       │   ├── idempotency.py
│       │   ├── m4.py
│       │   ├── middleware.py
│       │   └── models.py
│       ├── data/
│       │   ├── __init__.py
│       │   ├── database.py
│       │   ├── repository.py
│       │   └── seed.py
│       └── services/
│           ├── __init__.py
│           ├── core.py
│           ├── jobs.py
│           └── uploads.py
├── tests/
│   ├── test_m3_api.py
│   └── test_m4_jobs.py
├── pyproject.toml
├── README.md
└── requirements-lock.txt
```

`.venv/`, `.env`, SQLite databases, and generated Python cache files are local
runtime files and are not source files to copy into another checkout.
