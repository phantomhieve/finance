FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DJANGO_LOG_FORMAT=json \
    GUNICORN_BIND=0.0.0.0:8000 \
    GUNICORN_WORKERS=2 \
    GUNICORN_TIMEOUT=120 \
    GUNICORN_ERROR_LOG=-

WORKDIR /app

RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin app

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --chown=1000:1000 . /app/

RUN mkdir -p /app/media /app/staticfiles \
    && chown -R 1000:1000 /app/media /app/staticfiles

USER 1000:1000

RUN DJANGO_SECRET_KEY="build-only-placeholder-0123456789abcdef0123456789" \
    DJANGO_DEBUG="False" \
    DJANGO_ALLOWED_HOSTS="localhost,127.0.0.1" \
    python manage.py collectstatic --noinput

EXPOSE 8000

CMD ["gunicorn", "pftracker.asgi:application", "-c", "gunicorn.conf.py"]
