FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --no-deps -r requirements.lock
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY nimbus nimbus
COPY config config
COPY prompts prompts
COPY data data
COPY tests tests
CMD ["uvicorn", "nimbus.agent:app", "--host", "0.0.0.0", "--port", "8000"]
