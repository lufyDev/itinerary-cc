# The read-only replay deployment.
#
# What is NOT in this image, and why that is the point:
#
#   * the `claude` CLI          -- the deployment does not run the agent
#   * an ANTHROPIC_API_KEY      -- so there is no key here to leak
#   * node, npm, the MCP servers -- nothing to launch without a run
#
# It is a Python process that reads Postgres and writes SSE. The agent ran on my
# machine; this serves what it did. That is why the image is ~150MB instead of
# ~1.5GB, and why a public URL costs nothing per visitor.
#
#   docker build -t itinerary-cc .
#   docker run -p 8010:8010 -e DATABASE_URL=... -e ITINERARY_CC_READONLY=1 itinerary-cc
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ITINERARY_CC_READONLY=1 \
    HOST=0.0.0.0 \
    PORT=8010

WORKDIR /app

# Dependencies before source, so editing a .py does not reinstall psycopg.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Only what the server actually reads. runner.py comes along because server.py
# imports it for DEFAULT_MODEL -- it is never invoked here, since READONLY
# refuses before anything could launch.
COPY db.py runner.py server.py ./
COPY schema/ ./schema/
COPY static/ ./static/
COPY scripts/ ./scripts/
COPY demo/ ./demo/

EXPOSE 8010

# Seed first, then serve. `load` is idempotent, so every restart and redeploy
# runs it harmlessly -- which also means a wiped database heals itself on the
# next boot instead of serving an empty page.
CMD ["sh", "-c", "python scripts/seed.py load && python server.py"]
