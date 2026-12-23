FROM python:3.15-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 HOME=/tmp LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false
WORKDIR /worker
COPY langgraph/requirements.lock /worker/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /worker/requirements.lock
COPY contract/python /worker/contract
COPY runtime /worker/runtime
COPY langgraph /worker/langgraph
RUN pip install --no-cache-dir --no-deps /worker/contract /worker/runtime /worker/langgraph
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "helm_langgraph_worker"]
