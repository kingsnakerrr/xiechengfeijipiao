FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates tar \
    && ARCH="$(dpkg --print-architecture)" \
    && curl -fsSL "https://github.com/SagerNet/sing-box/releases/download/v1.11.4/sing-box-1.11.4-linux-${ARCH}.tar.gz" -o /tmp/sb.tar.gz \
    && tar -xzf /tmp/sb.tar.gz -C /tmp \
    && mv "/tmp/sing-box-1.11.4-linux-${ARCH}/sing-box" /usr/local/bin/sing-box \
    && chmod +x /usr/local/bin/sing-box \
    && rm -rf /tmp/sb.tar.gz "/tmp/sing-box-1.11.4-linux-${ARCH}" /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt \
    && playwright install chromium --with-deps

COPY app ./app
COPY static ./static
COPY run.py .

ENV HOST=0.0.0.0
ENV PORT=8088
ENV DATA_DIR=/app/data

EXPOSE 8088

CMD ["python", "run.py"]
