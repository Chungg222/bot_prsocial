FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv/bot
COPY deployment/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY migrations ./migrations
COPY ig_engine.py prsocial.py webkey.py ./
USER 10001:10001
CMD ["python","-m","app","gateway"]
