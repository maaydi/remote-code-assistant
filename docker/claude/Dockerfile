# Image used by the Docker runtime of the RCA server for Claude Code.
# Build:  docker build -t rca-claude:latest docker/claude
# To bump Claude Code CLI, change CLAUDE_CODE_VERSION (or pass --build-arg CLAUDE_CODE_VERSION=x.y.z)
# and re-run the server's agent checks (`rca doctor` / a `--dry-run` job).
FROM node:22-bookworm

ARG CLAUDE_CODE_VERSION=2.1.358
RUN npm install --global "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

# The RCA server also passes an explicit --user at run time; this is the safe default
# for anyone running the image by hand.
USER node
