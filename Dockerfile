FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

# A new named volume inherits the ownership and mode of this data directory.
RUN groupadd --gid 10001 settlebot \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp \
        --shell /usr/sbin/nologin settlebot \
    && install -d -o settlebot -g settlebot -m 0700 /var/lib/settlebot

WORKDIR /app

COPY requirements.txt constraints.txt ./
RUN pip install -r requirements.txt -c constraints.txt

# Named paths keep private files out even if the ignore file is missing.
COPY main.py config.yaml ./
COPY data/vendor_master.json data/vendor_tax_details.json data/
COPY data/check_samples/ data/check_samples/
COPY rules/ rules/
COPY settlebot/ settlebot/
COPY site/ site/
COPY tests/fixtures/ tests/fixtures/
COPY docs/media/settlebot-film.mp4 docs/media/settlebot-film.vtt docs/media/

# Code stays owned by root and readable by the app user.
RUN python -m compileall -q main.py settlebot \
    && chmod -R a+rX /app

ENV HOME=/tmp \
    SETTLEBOT_HOME=/var/lib/settlebot

USER 10001:10001
EXPOSE 8080

# The app accepts only its public host name, so the check sends that name.
HEALTHCHECK --interval=15s --timeout=6s --start-period=40s --retries=5 \
    CMD ["python", "-c", "import http.client, os, sys; from urllib.parse import urlsplit; host = urlsplit(os.getenv('PUBLIC_ORIGIN') or 'http://localhost').netloc; c = http.client.HTTPConnection('127.0.0.1', 8080, timeout=5); c.request('GET', '/healthz', headers={'Host': host}); sys.exit(0 if c.getresponse().status == 200 else 1)"]

CMD ["python", "-m", "settlebot.portal", "--host", "0.0.0.0", "--port", "8080"]
