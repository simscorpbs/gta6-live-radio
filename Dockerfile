FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg pulseaudio pulseaudio-utils && rm -rf /var/lib/apt/lists/* && useradd --system --user-group gta6audio
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY bridge/ ./bridge/
RUN mkdir -p /app/data /run/gta6-pulse
EXPOSE 8790
CMD ["python", "bridge/bridge.py"]
