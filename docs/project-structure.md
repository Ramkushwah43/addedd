# Project folder structure

Combined project layout through M5. The supplied `src/assistant` layout stays intact; later milestones add packages inside it.

```text
Local Desktop Assistant/
|-- .env.example
|-- alembic.ini
|-- alembic/
|   |-- env.py
|   `-- versions/
|       |-- 0001_m2_data_layer.py
|       |-- 0002_m3_api_support.py
|       |-- 0003_m4_jobs_and_uploads.py
|       `-- 0004_m5_llm_gateway.py
|-- docs/
|   |-- m1-plan.md
|   |-- m2-plan.md / m2-design.md
|   |-- m3-plan.md / m3-design.md
|   |-- m4-plan.md / m4-design.md
|   |-- m5-plan.md / m5-design.md
|   |-- project-structure.md
|   `-- gap-log.md
|-- scripts/
|   |-- demo_m2_data_layer.py
|   `-- import_seed_m2.py
|-- src/assistant/
|   |-- api/
|   |   |-- app.py
|   |   |-- m4.py
|   |   |-- m5.py
|   |   |-- idempotency.py
|   |   `-- middleware.py
|   |-- data/
|   |   |-- database.py
|   |   |-- repository.py
|   |   `-- seed.py
|   `-- services/
|       |-- core.py
|       |-- jobs.py
|       |-- uploads.py
|       |-- llm.py
|       `-- agents.py
|-- tests/
|   |-- test_m3_api.py
|   |-- test_m4_jobs.py
|   |-- test_m4_coverage.py
|   `-- test_m5_llm.py
|-- pyproject.toml
|-- README.md
`-- requirements-lock.txt
```

`.venv/`, `.env`, SQLite databases, and Python cache files are runtime files, not source files to copy into another checkout.
