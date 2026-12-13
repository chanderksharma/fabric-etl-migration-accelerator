# python:3.12-slim multi-arch image index, resolved 2026-12-13. Dependabot (docker
# ecosystem) proposes digest updates; keep both stages on the same digest.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS wheels
WORKDIR /build
COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY packages/ ./packages/
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /wheels \
        ./packages/etl-migration-core \
        ./packages/etl-portfolio-assessment \
        ./packages/etl-source-databricks \
        ./packages/etl-target-fabric \
        .

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
RUN groupadd --system accelerator \
    && useradd --system --gid accelerator --home-dir /app --no-create-home accelerator \
    && mkdir -p /data \
    && chown accelerator:accelerator /app /data
COPY requirements/runtime.txt /tmp/requirements/runtime.txt
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements/runtime.txt \
    && rm -rf /tmp/requirements
COPY --from=wheels /wheels/*.whl /tmp/wheels/
RUN pip install --no-cache-dir --no-index --no-deps \
        /tmp/wheels/etl_migration_core-*.whl \
        /tmp/wheels/etl_portfolio_assessment-*.whl \
        /tmp/wheels/etl_source_databricks-*.whl \
        /tmp/wheels/etl_target_fabric-*.whl \
        /tmp/wheels/fabric_etl_migration_accelerator-*.whl \
    && pip check \
    && rm -rf /tmp/wheels
ENV ACCELERATOR_MODE=server
ENV ACCELERATOR_ALLOW_LOCAL_FILESYSTEM=false
ENV ACCELERATOR_STATE_DIR=/data
USER accelerator
EXPOSE 8050
VOLUME /data
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8050/health', timeout=3)"
CMD ["uvicorn", "accelerator.api:app", "--host", "0.0.0.0", "--port", "8050"]
