FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend.py agent_config.py server.py ./
COPY static ./static
COPY data ./data
ENV PYTHONUNBUFFERED=1
CMD exec uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080}
