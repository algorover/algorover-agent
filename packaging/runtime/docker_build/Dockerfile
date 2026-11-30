FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive \
    UV_PYTHON_INSTALL_DIR=/opt/python \
    PATH=/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    TMPDIR=/opt/build-temp

RUN mkdir -p /opt/build-temp \
    && chmod 1777 /opt/build-temp \
    && apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl xz-utils git libstdc++6 libatomic1 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

RUN curl -LsSf https://astral.sh/uv/0.11.18/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh \
    && uv python install 3.12 \
    && ln -s "$(uv python find 3.12)" /usr/local/bin/python3.12 \
    && chmod -R a+rX /opt/python

ARG TARGETARCH
ARG NODE_VERSION=24.22.2
RUN case "${TARGETARCH}" in \
      arm64) node_arch=arm64; node_sha=eb187837a2230d4047161ac0be008584e16b46f726e9c9490ee35dc6b17d9ba8 ;; \
      amd64) node_arch=x64; node_sha=48cc0e21e048790e54c0cf5749c2725005313d652651c40b7a21feb9697aaf75 ;; \
      *) echo "unsupported Node architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /opt/build-temp/node.tar.xz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${node_arch}.tar.xz" \
    && echo "${node_sha}  /opt/build-temp/node.tar.xz" | sha256sum -c - \
    && tar -xJf /opt/build-temp/node.tar.xz -C /usr/local --strip-components=1 \
    && rm /opt/build-temp/node.tar.xz \
    && node --version \
    && test "$(getconf GNU_LIBC_VERSION)" = 'glibc 2.35'
