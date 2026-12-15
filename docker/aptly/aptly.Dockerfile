FROM debian:trixie-slim

ARG APTLY_TARGET=release

RUN export DEBIAN_FRONTEND=noninteractive; apt-get update -y && apt-get full-upgrade -y && apt-get install -y --no-install-recommends \
    curl gnupg apg ca-certificates apache2-utils && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# APTLY_TARGET release or ci: from repo.aptly.info; file:<path>: the deb copied to docker/aptly/debs by the Makefile
COPY docker/aptly/debs/ /tmp/debs/
RUN export DEBIAN_FRONTEND=noninteractive; \
    if [ "${APTLY_TARGET#file:}" != "${APTLY_TARGET}" ]; then \
        apt-get update && apt-get install -y --no-install-recommends /tmp/debs/*.deb; \
    else \
        echo deb [signed-by=/etc/apt/keyrings/aptly.asc] http://repo.aptly.info/${APTLY_TARGET} trixie main > /etc/apt/sources.list.d/aptly.list && \
        curl -f https://www.aptly.info/pubkey.txt -o /etc/apt/keyrings/aptly.asc && apt-get update && \
        apt-get install -y --no-install-recommends aptly; \
    fi && \
    rm -rf /tmp/debs && apt-get clean && rm -rf /var/lib/apt/lists/*

RUN useradd --uid 7777 -m --shell /bin/sh --home-dir /var/lib/aptly aptly

ADD docker/aptly/start-aptly /usr/local/sbin/start-aptly
ADD pkgdata/molior-aptly/usr/sbin/create-aptly-keys /usr/local/sbin/

CMD ["start-aptly"]
