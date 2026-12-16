# Build the pinned offline CIViC + DOID SQLite index once on the build
# platform so multi-arch (amd64/arm64) release builds embed the identical
# file and timestamp. The builder uses only the Python standard library.
FROM --platform=$BUILDPLATFORM python:3.12-slim AS civic-snapshot

WORKDIR /build

COPY scripts/build_civic_snapshot.py ./scripts/build_civic_snapshot.py
COPY data/civic/manifest.pinned.json ./data/civic/manifest.pinned.json

RUN set -e; \
    for attempt in 1 2 3; do \
        rm -rf /build/raw /build/out && mkdir -p /build/raw /build/out && \
        python scripts/build_civic_snapshot.py \
            --pinned-manifest data/civic/manifest.pinned.json \
            --source-dir /build/raw \
            --output-db /build/out/civic_01-Dec-2026.sqlite \
            --output-manifest /build/out/civic_01-Dec-2026.sqlite.manifest.json \
            --download && break; \
        if [ "$attempt" = 3 ]; then echo "CIViC snapshot build failed" >&2; exit 1; fi; \
        sleep 5; \
    done && \
    chmod 644 /build/out/civic_01-Dec-2026.sqlite /build/out/civic_01-Dec-2026.sqlite.manifest.json

FROM python:3.12-slim

WORKDIR /app

# Optional local-agent CLIs for development-only local backend mode.
# Build with: docker build --build-arg INSTALL_LOCAL_AGENTS=true ...
ARG INSTALL_LOCAL_AGENTS=false
RUN if [ "$INSTALL_LOCAL_AGENTS" = "true" ]; then \
        apt-get update && apt-get install -y --no-install-recommends nodejs npm && \
        npm install -g @openai/codex @anthropic-ai/claude-code && \
        npm cache clean --force && \
        rm -rf /var/lib/apt/lists/*; \
    fi

# Copy dependency spec first for layer caching
COPY pyproject.toml ./

# Install runtime dependencies straight from pyproject.toml, in their own
# layer, so a source-only change below doesn't reinstall every dependency.
# tomllib is stdlib on this Python version, so no extra parser is needed.
RUN pip install --no-cache-dir hatchling && \
    python -c "import tomllib; deps = tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']; open('requirements.txt', 'w').write('\n'.join(deps))" && \
    pip install --no-cache-dir -r requirements.txt

# Amazon RDS CA bundle, for optional verified MySQL TLS. Not used unless a
# deployment's DB_URL has ?sslMode=VERIFY_IDENTITY (this is the default bundle
# then; src/mysql_tls.py DEFAULT_MYSQL_SSL_CA) or MYSQL_SSL_CA names it. Downloaded
# with a 30s timeout and up to 3 attempts, then loaded as a CA bundle so a bad
# or empty download fails the build.
RUN mkdir -p /app/certs && \
    for attempt in 1 2 3; do \
        python -c "import urllib.request; data = urllib.request.urlopen('https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem', timeout=30).read(); open('/app/certs/rds-global-bundle.pem', 'wb').write(data)" && break; \
        if [ "$attempt" = 3 ]; then echo "RDS CA bundle download failed" >&2; exit 1; fi; \
        sleep 5; \
    done && \
    python -c "import ssl; n = ssl.create_default_context(cafile='/app/certs/rds-global-bundle.pem').cert_store_stats()['x509_ca']; assert n > 0, 'RDS CA bundle has no CA certificates'; print(f'RDS CA bundle: {n} CA certificates')" && \
    chmod 644 /app/certs/rds-global-bundle.pem

COPY src/ ./src/
COPY benchmarks/ ./benchmarks/

# Install the project itself (console script + package metadata) against
# the dependencies already installed above, so pyproject.toml stays the
# single source of truth for what this image needs.
RUN pip install --no-cache-dir --no-deps --no-build-isolation .

# Non-root user for K8s security context
RUN useradd -m appuser && chown -R appuser /app

# Pinned, verified offline CIViC + DOID SQLite index and build manifest.
# Copied after chown so both stay root-owned and mode 0644 (readable by any
# user, not writable by appuser). Raw TSVs and DOID JSON are not shipped.
COPY --from=civic-snapshot /build/out/civic_01-Dec-2026.sqlite /app/data/civic/civic_01-Dec-2026.sqlite
COPY --from=civic-snapshot /build/out/civic_01-Dec-2026.sqlite.manifest.json /app/data/civic/civic_01-Dec-2026.sqlite.manifest.json

USER appuser

# Verify as appuser that the default configured CIViC index opens read-only
# with the expected pinned release/DOID versions and manifest SHA-256.
RUN python -B -c "import hashlib, json; from pathlib import Path; from src.config import Settings; from src.pipeline.civic_index import CivicSnapshotIndex; db = Path(Settings(_env_file=None).civic_index_path); manifest = json.loads(Path(f'{db}.manifest.json').read_text(encoding='utf-8')); h = hashlib.sha256(); f = db.open('rb'); [h.update(c) for c in iter(lambda: f.read(1048576), b'')]; f.close(); assert h.hexdigest() == manifest['output_index']['sha256'], 'CIViC index SHA-256 mismatch'; idx = CivicSnapshotIndex(db); meta = idx.get_metadata(); idx.close(); assert meta['civic_release'] == '01-Dec-2026', meta; assert meta['doid_version'] == 'v2026-11-30', meta; print(f'Verified CIViC index {db}: release={meta[\"civic_release\"]}, doid={meta[\"doid_version\"]}, sha256={h.hexdigest()[:12]}...')"

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=4).read()" || exit 1

CMD ["ddtrace-run", "python", "-m", "uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000"]
