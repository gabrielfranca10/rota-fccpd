# Uma única imagem para os três serviços (gateway, pedidos, frota): muda só o comando.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY rota/ rota/
COPY scripts/ scripts/
COPY tests/ tests/

# não roda como root dentro do container. /dados é onde pedidos e frota gravam o SQLite: um
# volume novo herda dono e permissões desta pasta.
RUN useradd --system --uid 10001 --no-create-home rota  && mkdir -p /dados /app/docs/bench && chown rota:rota /dados /app/docs/bench
USER rota

EXPOSE 8080
HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=5 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2)"]

ENTRYPOINT ["python", "-m", "rota.distribuido"]
CMD ["gateway"]
