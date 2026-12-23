# The clean machine for tools/install-test.sh: a stock Debian with what QUICKSTART §0 lists (git, Python, tmux)
# and pipx, and nothing of AgentryKit. Runs as an ordinary user; no sudo, no network use by the test itself except
# `pipx run build` fetching setuptools. Built and run only by tools/install-test.sh.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip python3-venv pipx git tmux ca-certificates procps \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 1000 --user-group --create-home --shell /bin/bash dev
COPY stub-claude /usr/local/bin/claude
COPY --chown=dev:dev src /src
RUN chmod 755 /usr/local/bin/claude
USER dev
# a signed-in claude has made its folder; the stub does not
RUN mkdir -p /home/dev/.claude
WORKDIR /home/dev
ENV HOME=/home/dev LANG=C.UTF-8
ENTRYPOINT ["/bin/bash", "/src/tools/install-test/inside.sh"]
