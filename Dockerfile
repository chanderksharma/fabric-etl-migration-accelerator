# python:3.12-slim multi-arch image index, resolved 2026-12-13. Dependabot (docker
# ecosystem) proposes digest updates; keep both stages on the same digest.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS wheels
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

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app
RUN groupadd --system accelerator \
    && useradd --system --gid accelerator --home-dir /app --no-create-home accelerator \
    && mkdir -p /data \
    && chown accelerator:accelerator /app /data
COPY requirements/runtime.txt requirements/scale-out.txt /tmp/requirements/
# scale-out.txt is a superset of runtime.txt that adds the Azure Blob Storage, Azure
# Identity, and PostgreSQL clients, so one image serves every role and deployment shape.
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements/runtime.txt \
    && pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements/scale-out.txt \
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
COPY --chmod=0755 deploy/docker/entrypoint.sh /usr/local/bin/accelerator-entrypoint
RUN sed -i 's/\r$//' /usr/local/bin/accelerator-entrypoint
ENV ACCELERATOR_MODE=server
ENV ACCELERATOR_ALLOW_LOCAL_FILESYSTEM=false
ENV ACCELERATOR_STATE_DIR=/data
USER accelerator
EXPOSE 8050
VOLUME /data
# HTTP roles answer /health; worker replicas have no listener and report liveness through
# the heartbeat file their queue loop touches.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8050/health', timeout=3)" \
        || tool worker --healthcheck
# Roles: no argument (ACCELERATOR_ROLE, default "all"), "api", "worker", or "migrate".
ENTRYPOINT ["/usr/local/bin/accelerator-entrypoint"]
CMD []
