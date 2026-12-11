FROM python:3.14-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY receiver.py RootCA.pem ./
USER 65532:65532
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/app/receiver.py"]
