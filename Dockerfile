FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ \
    fastapi uvicorn httpx ldap3 paramiko
COPY app.py .
COPY static ./static
ENV DB_PATH=/data/llmgate.db
ENV CACHE_DIR=/data/node_exporter
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
