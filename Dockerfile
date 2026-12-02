FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DISPLAY=:99 \
    CHROME_PATH=/usr/local/bin/follower-chromium \
    CHROME_PROFILE_DIR=/home/follower/chromium

RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium fonts-liberation x11-utils xvfb \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 follower \
    && useradd --uid 10001 --gid follower --create-home follower \
    && install -d -o follower -g follower /app/data /home/follower/chromium

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY run.py .
COPY src/ src/
COPY --chmod=0755 docker/start-display docker/follower-chromium /usr/local/bin/

RUN install -d -m 1777 /tmp/.X11-unix
USER follower
EXPOSE 8765
ENTRYPOINT ["start-display"]
CMD ["python", "run.py", "serve", "--host", "0.0.0.0", "--port", "8765"]
