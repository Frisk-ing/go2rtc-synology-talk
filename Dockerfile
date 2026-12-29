FROM python:3.12-slim-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends libopus0 ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/talk/app
COPY app/*.py ./
RUN python -B -c "import bridge, shutil; assert bridge._LIB and shutil.which('ffmpeg')"
USER 65534:65534
HEALTHCHECK --interval=60s --timeout=6s --start-period=10s --retries=3 \
    CMD ["python", "-B", "verify.py", "health"]
ENTRYPOINT ["python", "-B", "-u", "bridge.py"]
