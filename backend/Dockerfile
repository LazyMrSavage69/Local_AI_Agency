# Backend image: FastAPI + agents.
# Slim base, no compilers in final image, runs as non-root.
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Build deps for chromadb + sentence-transformers wheels.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential git \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt /app/backend/requirements.txt

# Install CPU-only PyTorch FIRST so the sentence-transformers wheel (pulled in
# transitively by chromadb) doesn't drag in the full CUDA build. Saves ~3.5GB
# of image size and -- more importantly -- keeps the RTX 2050's 4GB VRAM free
# for Ollama models (per CLAUDE.md hardware spec). Embedding throughput on
# CPU is fine: ~50ms per chunk on MiniLM, dwarfed by Ollama LLM latency.
RUN pip install --index-url https://download.pytorch.org/whl/cpu \
        torch==2.4.1+cpu \
    && pip install -r /app/backend/requirements.txt

COPY backend /app/backend

# Persistent state (chroma + task log + workspace) all live under volumes
# mounted by docker-compose. Create the empty mount points up front.
RUN mkdir -p /app/memory /app/workspace /app/workspace/project

RUN useradd --create-home --uid 1000 forge \
    && chown -R forge:forge /app
USER forge

EXPOSE 8000
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
