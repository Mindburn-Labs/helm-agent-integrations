# The kit's runner image: the stubs, the A2A client and the checks, plus the reference worker
# the kit's own tests use. Build context is workers/:
#   docker build -f workers/conformance/Dockerfile -t helm-worker-conformance workers
FROM python:3.15-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /kit
COPY contract/python /kit/contract
COPY conformance /kit/conformance
RUN pip install --no-cache-dir /kit/contract /kit/conformance
