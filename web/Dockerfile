# Build context is the repo root (the web app depends on the fitness-api
# library in ../library, and the React UI in ./ui):
#   docker build -f web/Dockerfile .

# --- UI build ---------------------------------------------------------------
FROM node:22-alpine AS ui
WORKDIR /ui
COPY web/ui/package.json web/ui/package-lock.json ./
RUN npm ci
COPY web/ui ./
RUN npm run build

# --- App --------------------------------------------------------------------
FROM python:3.12-slim

WORKDIR /app

# Install the core library first so the web app's fitness-api dependency
# resolves to the local build (it is not published to PyPI).
COPY library/pyproject.toml library/README.md ./library/
COPY library/src ./library/src
RUN pip install --no-cache-dir ./library

COPY web/pyproject.toml ./web/
COPY web/src ./web/src
RUN pip install --no-cache-dir ./web

# Built React UI, served by the app from the installed package's static dir.
COPY --from=ui /ui/dist /usr/local/lib/python3.12/site-packages/fitness_web/static/app

EXPOSE 8000
CMD ["uvicorn", "fitness_web.app:app", "--host", "0.0.0.0", "--port", "8000"]
