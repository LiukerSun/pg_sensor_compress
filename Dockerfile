ARG PG_IMAGE=postgres:18
FROM ${PG_IMAGE} AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
    make gcc libc6-dev libzstd-dev postgresql-server-dev-${PG_MAJOR} \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY Makefile *.control ./
COPY src/ src/
RUN make with_llvm=no && make with_llvm=no install DESTDIR=/stage

FROM ${PG_IMAGE}
COPY --from=build /stage/ /
