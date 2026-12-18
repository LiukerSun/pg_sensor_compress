#!/usr/bin/env bash
# Run inside the disposable Debian postgres container created by check.sh.
set -euo pipefail
: "$PACKAGE_VERSION" "$EXT_VERSION"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
    build-essential postgresql-server-dev-18 libzstd-dev python3 > /tmp/apt-log ||
    { tail -100 /tmp/apt-log; exit 1; }

export PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
"$PG_CONFIG" --version
test "$(dpkg --print-architecture)" = amd64
test -r "$("$PG_CONFIG" --pgxs)"
cp -R /src /tmp/build
cd /tmp/build
make -j2 PG_CONFIG="$PG_CONFIG" with_llvm=no
stage=/tmp/package
make PG_CONFIG="$PG_CONFIG" with_llvm=no install DESTDIR="$stage"
mkdir -p "$stage/DEBIAN"
cat > "$stage/DEBIAN/control" <<EOF
Package: postgresql-18-sensor-compress
Version: $PACKAGE_VERSION
Section: database
Priority: optional
Architecture: amd64
Maintainer: pg_sensor_compress maintainers <32071915+LiukerSun@users.noreply.github.com>
Depends: postgresql-18, libc6 (>= 2.41), libzstd1
Description: Lossless PostgreSQL sensor compression and relational archives
 SQL extension version $EXT_VERSION for PostgreSQL 18 on Debian 13.
EOF
# Build the installable package first. All database tests use this package.
dpkg-deb --root-owner-group --build "$stage" /tmp/extension.deb
dpkg -i /tmp/extension.deb
test "$(dpkg-query --show --showformat='${Version}' postgresql-18-sensor-compress)" = "$PACKAGE_VERSION"
chown -R postgres:postgres /tmp/build
runuser -u postgres -- initdb -D /tmp/ci-data --locale=C -E UTF8 \
    --auth-local=peer --auth-host=reject > /dev/null
runuser -u postgres -- pg_ctl -w -t 45 -D /tmp/ci-data -l /tmp/pg.log \
    -o "-c listen_addresses='' -k /var/run/postgresql" start
runuser -u postgres -- make PG_CONFIG="$PG_CONFIG" with_llvm=no \
    CONTRIB_TESTDB=sc_regression installcheck || {
    cat regression.diffs /tmp/pg.log
    exit 1
}
runuser -u postgres -- python3 -B ci/archive_roundtrip.py
# Exercise the installed package on small disposable fixtures. Timing
# thresholds belong to isolated candidate measurements, never shared CI.
runuser -u postgres -- python3 -B benchmarks/candidate_scale.py \
    --candidate-version "$EXT_VERSION" --rows 100000 200000 --output /tmp/scale.json
runuser -u postgres -- python3 -B benchmarks/candidate_memory.py \
    --candidate-version "$EXT_VERSION" --clients 1 2 --budgets 0 1 16 --output /tmp/memory.json
runuser -u postgres -- python3 -B benchmarks/candidate_mixed.py \
    --candidate-version "$EXT_VERSION" --seconds 2 --writers 2 --archivers 2 \
    --move-batch 1000 --output /tmp/mixed.json
python3 -B benchmarks/check_candidate.py /tmp/scale.json /tmp/mixed.json /tmp/memory.json
runuser -u postgres -- createdb baseline
runuser -u postgres -- createdb realtime
runuser -u postgres -- psql -Xw -v ON_ERROR_STOP=1 -d realtime \
    -c 'CREATE EXTENSION sensor_compress;'
test "$(runuser -u postgres -- psql -XwAt -d realtime \
    -c "SELECT extversion FROM pg_extension WHERE extname='sensor_compress'")" = "$EXT_VERSION"
