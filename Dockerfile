FROM python:3.13-slim

# Create a non-root user with the same UID/GID as the Telemt container
RUN groupadd --gid 65532 nonroot \
    && useradd --uid 65532 --gid 65532 --create-home --shell /usr/sbin/nologin nonroot

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY telemt_manager.py .

RUN chown -R 65532:65532 /app

USER 65532:65532

EXPOSE 8000

CMD ["uvicorn", "telemt_manager:app", "--host", "0.0.0.0", "--port", "8000"]