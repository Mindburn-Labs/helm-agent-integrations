FROM python:3.12-slim-trixie@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONPATH=/worker HOME=/tmp
WORKDIR /worker
COPY worker/requirements.lock /worker/requirements.lock
# The worker shows the organization's time, so an image without the time zones must not build.
RUN python -c "import zoneinfo; zoneinfo.ZoneInfo('Pacific/Auckland')"
RUN pip install --no-cache-dir --require-hashes -r /worker/requirements.lock
# The three packages are plain Python: copied, not built, so nothing unpinned is downloaded.
COPY contract/python/helm_worker_contract /worker/helm_worker_contract
COPY runtime/helm_worker_runtime /worker/helm_worker_runtime
COPY worker/helm_worker /worker/helm_worker
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "helm_worker"]
