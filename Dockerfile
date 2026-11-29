FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 TZ=America/New_York
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY trader ./trader
COPY config.example.yaml config.robinhood.example.yaml config.webull.example.yaml config.swing.example.yaml ./

RUN mkdir -p /app/state
VOLUME ["/app/state"]
CMD ["python", "-m", "trader", "daemon"]
