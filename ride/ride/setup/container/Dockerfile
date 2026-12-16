# check=skip=InvalidDefaultArgInFrom
ARG UV_VERSION
ARG PYTHON_VERSION
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv-dist
FROM public.ecr.aws/docker/library/python:${PYTHON_VERSION}-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git curl ca-certificates gosu procps unzip gnupg bc jq libxml2 \
 && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
      | gpg --dearmor -o /usr/share/keyrings/nodesource.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/nodesource.gpg] https://deb.nodesource.com/node_24.x nodistro main" \
      > /etc/apt/sources.list.d/nodesource.list \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends nodejs gh \
 && rm -rf /var/lib/apt/lists/*

COPY --from=uv-dist /uv /usr/local/bin/uv

COPY .bro-container/prelude.sh .bro-container/log.sh .bro-container/strict.sh \
     .bro-container/install_awscli.sh /tmp/bro-shell/
RUN bash -e /tmp/bro-shell/install_awscli.sh \
 && rm -rf /tmp/bro-shell

RUN useradd -m -u 1000 -s /bin/bash ride

# Interactive `ride exec` shells show the session banner once the runtime volume
# puts `ride` on PATH.
RUN cat >> /home/ride/.bashrc <<'EOF'

if [ -z "${RIDE_BANNER_SHOWN:-}" ] && command -v ride >/dev/null 2>&1; then
  export RIDE_BANNER_SHOWN=1
  ride banner || true
fi
EOF

# The base image ships no bytecode, and a session's container is thrown away, so
# whatever its interpreters compile at run time dies with it.
RUN python -m compileall -q -j0 "$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')"

WORKDIR /tree
ARG IMAGE_RIDE_IN_CONTAINER
ARG IMAGE_PATH
ARG IMAGE_UV_LINK_MODE
RUN [ -n "$IMAGE_RIDE_IN_CONTAINER" ] && [ -n "$IMAGE_PATH" ] && [ -n "$IMAGE_UV_LINK_MODE" ]
ENV UV_LINK_MODE=${IMAGE_UV_LINK_MODE}
ENV RIDE_IN_CONTAINER=${IMAGE_RIDE_IN_CONTAINER}
ENV PATH=${IMAGE_PATH}

# The entrypoint needs these before a workspace exists or the runtime volume is mounted.
COPY .bro-container/prelude.sh .bro-container/log.sh .bro-container/strict.sh /usr/local/lib/bro-shell/
COPY .bro-container/entrypoint.sh /usr/local/bin/ride-entrypoint
RUN chmod +x /usr/local/bin/ride-entrypoint
ENTRYPOINT ["/usr/local/bin/ride-entrypoint"]
