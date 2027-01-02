FROM python:3.12-slim AS build

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential unixodbc-dev freetds-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY services/connectivity/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

FROM python:3.12-slim

# FreeTDS + unixODBC for the SQL Server (mssql) driver via aioodbc.
# The driver dials the SSRF-checked IP, so FreeTDS verifies the certificate
# chain but cannot match the name: it has no setting for the name to check.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates unixodbc tdsodbc \
    && rm -rf /var/lib/apt/lists/* \
    && DRIVER=$(find /usr -name 'libtdsodbc.so' | head -n1) \
    && SETUP=$(find /usr -name 'libtdsS.so' | head -n1) \
    && test -n "$DRIVER" \
    && printf '%s\n' \
        '[FreeTDS]' \
        'Description=FreeTDS Driver' \
        "Driver=${DRIVER}" \
        "Setup=${SETUP}" \
        'FileUsage=1' \
        > /etc/odbcinst.ini \
    && mkdir -p /etc/freetds \
    && printf '%s\n' \
        '[global]' \
        'ca file = /etc/ssl/certs/ca-certificates.crt' \
        'check certificate hostname = no' \
        > /etc/freetds/freetds.conf \
    && useradd --system --uid 10001 --create-home --home-dir /home/holon holon

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY libs ./libs
COPY services/connectivity/app ./app

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app:/app/libs

USER 10001

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
