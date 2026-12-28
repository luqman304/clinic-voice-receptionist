FROM python:3.11-slim
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir -e . && useradd --create-home app && mkdir -p data && chown -R app /app
COPY config ./config
COPY scripts ./scripts
USER app
EXPOSE 8000
# One process on purpose: the background worker runs inside it.
CMD ["uvicorn", "receptionist.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
