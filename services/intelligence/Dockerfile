FROM python:3.12-slim

RUN useradd --system --uid 10001 --create-home --home-dir /home/holon holon
WORKDIR /app

COPY services/intelligence/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY libs ./libs
COPY services/intelligence/app ./app

ENV PYTHONPATH=/app:/app/libs

USER 10001

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
