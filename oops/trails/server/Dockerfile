# syntax=docker/dockerfile:1
FROM bro-server-base

COPY build/bro-wheel/*.whl /tmp/bro-wheel/
RUN set -- /tmp/bro-wheel/*.whl \
 && uv pip install --system --no-cache "bro[trails-server,aws]" "$@" \
 && rm -rf /tmp/bro-wheel

ADD --chmod=0444 --checksum=sha256:90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /app/rds-ca.pem
ENV PGSSLROOTCERT=/app/rds-ca.pem

ARG AWS_REGION=us-east-1
ENV AWS_REGION=${AWS_REGION}
ENV BRO_STORE=/app/.configs
COPY oops/trails/server/creds.json ${BRO_STORE}/creds.json

COPY oops/trails/server/entries.json /app/entries.json

ENV PORT=8004
EXPOSE 8004

RUN install-launcher trails-server bro.trails.server.server

USER server

CMD ["trails-server", "--allow-env", "--entries", "/app/entries.json"]
