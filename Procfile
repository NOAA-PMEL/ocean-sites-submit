web: gunicorn ocean_sites.app:server --workers 4
workers: celery -A ocean_sites.app:celery_app worker --loglevel INFO --concurrency=4
worker-beat: celery -A ocean_sites.app:celery_app beat