FROM python:3.12-slim

WORKDIR /app
RUN pip install --no-cache-dir 'requests>=2.32.4,<3' 'curl_cffi>=0.7.0'
COPY admin_panel.py bot_menu.py ig_engine.py ig_worker.py multiuser.py order_log.py prsocial.py telegram_bot.py webkey.py ./

USER 10001:10001
CMD ["python", "-Bu", "telegram_bot.py"]
