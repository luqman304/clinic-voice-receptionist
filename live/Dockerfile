# The public sample page only. A client installation uses the Dockerfile in the parent folder.
FROM python:3.11-slim
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir -e . && useradd --create-home app
COPY config ./config
COPY sandbox ./sandbox
COPY live ./live
USER app
ENV PORT=10000
EXPOSE 10000
CMD ["sh", "-c", "exec uvicorn live.server:create_site --factory --host 0.0.0.0 --port $PORT"]
