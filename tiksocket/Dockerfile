# TikSocket 0.2.0 (commit fixado, sem tag no repositório oficial).
# Imagem base oficial do Playwright, igual à do Dockerfile do projeto.
FROM mcr.microsoft.com/playwright/python:v1.49.0-noble

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "git+https://github.com/qiyascc/tiksocket@2d5425c1dee543fe805fbc5488579fec5c3421c6" \
    && playwright install chromium

ENV TIKSOCKET_HOME=/data \
    TIKSOCKET_HOST=0.0.0.0 \
    TIKSOCKET_PORT=8787

VOLUME ["/data"]

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=4)"

ENTRYPOINT ["tiksocket"]
CMD ["serve", "--listen"]
