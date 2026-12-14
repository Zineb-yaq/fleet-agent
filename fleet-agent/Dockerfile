FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY common ./common
COPY simulator ./simulator
COPY ingestion ./ingestion
COPY scripts ./scripts
COPY db ./db
COPY services ./services
COPY dashboard ./dashboard
COPY knowledge ./knowledge
COPY models ./models
