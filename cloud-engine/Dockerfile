# 皮卡鱼云引擎 · 单容器镜像
FROM python:3.11-slim

WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PORT=8080

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ /srv/

# 引擎需要 libstdc++（slim 里通常已带，缺则补）
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && chmod +x /srv/engine/pikafish

EXPOSE 8080
CMD ["python", "server.py"]
