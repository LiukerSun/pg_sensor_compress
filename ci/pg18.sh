#!/usr/bin/env bash
# Run inside the disposable Debian postgres container created by check.sh.
set -euo pipefail
: "$PACKAGE_VERSION" "$EXT_VERSION"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
    build-essential postgresql-server-dev-18 libzstd-dev > /tmp/apt-log ||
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
runuser -u postgres -- createdb baseline
runuser -u postgres -- createdb realtime
runuser -u postgres -- psql -Xw -v ON_ERROR_STOP=1 -d realtime \
    -c 'CREATE EXTENSION sensor_compress;'
# Verify the plan and results. Runner timing is diagnostic, never a release gate.
runuser -u postgres -- psql -Xw -d realtime -v n=10000 -v rounds=2 \
    -f benchmarks/archive_stats.sql
runuser -u postgres -- psql -Xw -d realtime -v n=10000 -v rounds=2 \
    -f benchmarks/archive_pruning.sql
test "$(runuser -u postgres -- psql -XwAt -d realtime \
    -c "SELECT extversion FROM pg_extension WHERE extname='sensor_compress'")" = "$EXT_VERSION"
