FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

RUN useradd -m -u 10001 mcp
USER mcp
EXPOSE 8101
ENTRYPOINT ["mcsm-mcp"]
CMD ["--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8101"]
