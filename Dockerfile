# 수집 배치 이미지. 명령: daily(기본), migrate, glossary, bundle, check
# Fargate 작업 정의가 X86_64다(venfit-infra-central batch.tf)
FROM ghcr.io/astral-sh/uv:0.11.32@sha256:df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c AS uv

FROM python:3.12.16-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
COPY --from=uv /uv /usr/local/bin/uv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache
COPY . .
RUN useradd --system --no-create-home venfit
USER venfit
ENTRYPOINT ["python", "-m", "common.cli"]
CMD ["daily"]
