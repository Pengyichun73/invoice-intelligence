FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DEFAULT_TIMEOUT=120 PIP_RETRIES=10
WORKDIR /app
COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import subprocess, sys, tomllib; from pathlib import Path; config = tomllib.loads(Path('pyproject.toml').read_text(encoding='utf-8')); subprocess.check_call([sys.executable, '-m', 'pip', 'install', *config['build-system']['requires'], *config['project']['dependencies']])"
COPY README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --no-index --no-build-isolation --no-deps . \
    && python -m pip check
COPY migrations ./migrations
COPY alembic.ini ./
COPY scripts/rebuild-siliconflow-indexes.py ./scripts/rebuild-siliconflow-indexes.py
COPY docker/entrypoint.sh /usr/local/bin/invoice-entrypoint
RUN chmod 0755 /usr/local/bin/invoice-entrypoint
ENTRYPOINT ["invoice-entrypoint"]
CMD ["uvicorn", "invoice_intelligence.main:app", "--host", "0.0.0.0", "--port", "8000"]
