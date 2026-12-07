FROM python:3.12-slim

ENV PYTHONUTF8=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN useradd --uid 1000 --create-home aidm
WORKDIR /app
RUN chown aidm /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=aidm:aidm . .
USER aidm

EXPOSE 8000
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]