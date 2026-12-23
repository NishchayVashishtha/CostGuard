FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    COSTGUARD_DEMO=1 \
    DATABASE_URL=postgresql+psycopg://costguard@127.0.0.1:5432/costguard \
    GATEWAY_URL=http://127.0.0.1:9000

RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql postgresql-contrib \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 user

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN sed -i 's/\r$//' /app/start_space.sh \
    && chmod +x /app/start_space.sh \
    && mkdir -p /tmp/pgdata /tmp/pgrun \
    && chown -R 1000:1000 /app /tmp/pgdata /tmp/pgrun

USER user

EXPOSE 7860

CMD ["/app/start_space.sh"]
