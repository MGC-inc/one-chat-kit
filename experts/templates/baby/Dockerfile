# A standalone agent, deployable anywhere. Claim its home AFTER the container has its final
# identity (hostname + path are part of the binding) — usually on first start, not at build time.
FROM python:3.12-slim

WORKDIR /agent
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# ANTHROPIC_API_KEY and AGENT_HOME_SECRET come from the environment, never the image.
ENTRYPOINT ["python3", "bin/run.py"]
