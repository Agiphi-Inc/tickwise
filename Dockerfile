FROM python:3.15-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TICKWISE_DATA_DIR=/data
RUN useradd --create-home --uid 10001 tickwise && mkdir -p /data && chown tickwise /data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY tickwise ./tickwise
USER tickwise
EXPOSE 8000
CMD ["uvicorn", "tickwise.web:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
