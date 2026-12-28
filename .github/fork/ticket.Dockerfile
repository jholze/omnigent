FROM node:24-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS node
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
COPY --from=node /usr/local/ /usr/local/
RUN apt-get update && apt-get install -y --no-install-recommends git build-essential ca-certificates \
    && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir uv==0.13.4
WORKDIR /deps
COPY . .
RUN npm install -g "$(node -p 'require("./package.json").packageManager')" \
    && pnpm --filter ./web install --frozen-lockfile
RUN uv sync --locked --extra all --group test --no-install-project --no-dev
ENV PATH=/deps/.venv/bin:/deps/web/node_modules/.bin:$PATH HOME=/tmp PYTHONPATH=/src PYTHONDONTWRITEBYTECODE=1 UV_PROJECT_ENVIRONMENT=/deps/.venv UV_OFFLINE=1 UV_NO_SYNC=1
