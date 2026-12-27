FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.15.3-slim AS build
COPY --from=uv /uv /bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev

FROM python:3.15.3-slim
RUN useradd --uid 1000 rema && mkdir /data && chown rema:rema /data
ENV PATH=/app/.venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=build /app/.venv .venv
COPY rema.py .
USER rema
VOLUME /data
ENTRYPOINT ["python", "/app/rema.py"]
CMD ["run"]
