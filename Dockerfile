FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install chromium --with-deps

COPY app ./app
COPY static ./static
COPY run.py .

ENV HOST=0.0.0.0
ENV PORT=8088
ENV DATA_DIR=/app/data

EXPOSE 8088

CMD ["python", "run.py"]
