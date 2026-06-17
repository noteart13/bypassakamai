FROM python:3.10-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    QDRANT_URL=http://qdrant:6333 \
    COLLECTION=PropertyAddress \
    BROWSER_DISPLAY=none \
    XVFB_SCREEN=1920x1080x24

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        fonts-liberation \
        gnupg \
        unzip \
        wget \
        xauth \
        xvfb \
    && mkdir -p /etc/apt/keyrings \
    && wget -qO- https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor > /etc/apt/keyrings/google-linux.gpg \
    && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-linux.gpg] http://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends google-chrome-stable \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --upgrade pip \
    && pip install -r /app/requirements.txt

COPY property_scrapers /app/property_scrapers
COPY real_estate_property_addresses_selenium.py /app/
COPY qdrant_to_raw_html_selenium.py /app/
COPY property_com_au_sold_index_selenium.py /app/
COPY property_com_au_sold_html_selenium.py /app/
COPY australian_postcodes.csv /app/
COPY docker-entrypoint.sh /app/docker-entrypoint.sh

RUN chmod +x /app/docker-entrypoint.sh \
    && mkdir -p /data

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["help"]
