# Image used by the Docker runtime of the RCA server.
# Build:  docker build -t rca-copilot:latest docker/copilot
# To bump Copilot CLI, change COPILOT_VERSION (or pass --build-arg COPILOT_VERSION=x.y.z)
# and re-run the server's Copilot checks (`rca doctor` / a `--dry-run` job).
FROM node:22-bookworm

ARG COPILOT_VERSION=1.0.114
RUN npm install --global "@github/copilot@${COPILOT_VERSION}" \
    && npm cache clean --force

# The RCA server also passes an explicit --user at run time; this is the safe default
# for anyone running the image by hand.
USER node
