# Worker image: headful Chrome on a private virtual display, with the FOSS
# remote-screen stack (Xvfb, x11vnc, noVNC, websockify, openbox).
#
# Standalone on purpose: `docker compose up --build` must work on a clean host
# without building another image first.
#
#   docker build -f docker/view.Dockerfile -t apply-agent-view .
#   docker compose -f docker-compose.interv.yml up -d --build worker
FROM python:3.12-slim

WORKDIR /app

ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
# libatomic1: Playwright's bundled driver needs libatomic.so.1 before --with-deps
# can run. Chrome (branded build, has the mp3 codec the audio rung needs) is
# attempted too, but it does not exist for Linux arm64, so its failure is
# tolerated and stealth.launch() falls back to Chromium.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && pip install --no-cache-dir "playwright==1.57.0" "unstuck==0.6.1" \
    && chmod +x "$(python -c 'import unstuck,os;print(os.path.join(os.path.dirname(unstuck.__file__),"_bin","unstuck-engine"))')" \
    && playwright install --with-deps chromium \
    && (playwright install --with-deps chrome || echo "chrome channel unavailable, using chromium") \
    && apt-get install -y --no-install-recommends \
        xvfb x11vnc novnc websockify openbox xdotool \
    && rm -rf /var/lib/apt/lists/*

COPY src/ src/
COPY tests/ tests/
COPY answers/profile.template.json answers/profile.template.json
COPY README.md CLAUDE.md ./

# Optional local ASR for the audio rung (no torch, ~200MB).
ARG WITH_AUDIO=0
RUN if [ "$WITH_AUDIO" = "1" ]; then pip install --no-cache-dir faster-whisper; fi

RUN useradd --create-home app && chown -R app:app /app
USER app

ENV BROWSER_CHANNEL=chrome
# run.py allocates its own display/port per session, so no entrypoint wrapper
ENTRYPOINT ["python"]
CMD ["src/run.py", "--help"]
