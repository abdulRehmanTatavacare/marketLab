FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MARKET_LAB_BIND=0.0.0.0 \
    PORT=8810

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --system --gid 10001 marketlab \
    && useradd --system --uid 10001 --gid marketlab marketlab \
    && mkdir /app/data \
    && chown marketlab:marketlab /app/data

COPY app.py ./
COPY lab/ ./lab/
COPY sm/ ./sm/
COPY sx/ ./sx/
COPY web/ ./web/

USER marketlab
EXPOSE 8810
VOLUME ["/app/data"]
CMD ["python", "-u", "app.py"]
