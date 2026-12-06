# Builds Tapeback from the single tapeback-app.zip file in this repo.
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data/market PIP_ROOT_USER_ACTION=ignore
WORKDIR /srv
COPY tapeback-app.zip /tmp/app.zip
RUN python -m zipfile -e /tmp/app.zip /srv \
 && rm /tmp/app.zip \
 && test -f /srv/scripts/make_demo_data.py && test -f /srv/app/main.py \
 && pip install --no-cache-dir -r requirements.txt \
 && mkdir -p /data/market
EXPOSE 8000
CMD ["sh", "start.sh"]
