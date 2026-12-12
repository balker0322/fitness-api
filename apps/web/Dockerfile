# Build context is the repo root (the web app depends on the fitness-api
# library in the parent tree):
#   docker build -f apps/web/Dockerfile .
FROM python:3.12-slim

WORKDIR /app

# Install the core library first so the web app's fitness-api dependency
# resolves to the local build (it is not published to PyPI).
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY apps/web/pyproject.toml apps/web/README.md ./web/
COPY apps/web/src ./web/src
RUN pip install --no-cache-dir ./web

EXPOSE 8000
CMD ["uvicorn", "fitness_web.app:app", "--host", "0.0.0.0", "--port", "8000"]
