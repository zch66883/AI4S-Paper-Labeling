FROM public.ecr.aws/docker/library/python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/scripts:/app/server
WORKDIR /app
COPY wheels /opt/wheels
COPY requirements.txt /opt/requirements.txt
RUN python -m pip install --no-cache-dir --no-index --require-hashes --find-links=/opt/wheels -r /opt/requirements.txt && python -m pip check
USER 10001:10001
CMD ["python","-m","uvicorn","api:app","--host","0.0.0.0","--port","8000","--no-access-log","--no-server-header","--no-proxy-headers","--limit-concurrency","64"]
