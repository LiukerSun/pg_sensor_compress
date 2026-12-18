#!/usr/bin/env bash
# Build a committed revision. Only the new containers and temporary files are used.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
version=$(git show HEAD:sensor_compress.control | awk -F"'" '/^default_version *=/ {print $2}')
build=$1
[[ "$version" =~ ^[0-9]+\.[0-9]+$ && "$build" =~ ^[0-9]+$ ]]
package="$version.$build"
out=$(realpath "$2")
mkdir -p "$out"
tmp=$(mktemp -d)
pg="sc-pg-$(basename "$tmp")"
mysql="sc-mysql-$(basename "$tmp")"
cleanup() {
    docker rm -f "$pg" "$mysql" >/dev/null 2>&1 || true
    rm -rf -- "$tmp"
}
trap cleanup EXIT
src="sensor_compress-$package.tar.gz"
deb="postgresql-18-sensor-compress_${package}_debian13-amd64.deb"
git archive --format=tar.gz --prefix="sensor_compress-$package/" HEAD > "$out/$src"
tar -xzf "$out/$src" --strip-components=1 -C "$tmp"
python3 -B -m unittest discover -s "$tmp/ci" -p 'test_*.py' -v
docker run -d --name "$pg" --mount "type=bind,source=$tmp,target=/src,readonly" \
    -e PACKAGE_VERSION="$package" -e EXT_VERSION="$version" postgres:18-trixie sleep infinity
docker run -d --name "$mysql" --network none \
    -e MYSQL_ROOT_PASSWORD="$(openssl rand -hex 30)" -e MYSQL_DATABASE=checks mysql:8.0
docker exec "$pg" bash /src/ci/pg18.sh
python3 "$tmp/ci/parity.py" "$pg" "$mysql"
python3 -B "$tmp/ci/performance.py" "$pg" "$mysql" "$out" "$package" "$(git rev-parse HEAD)"
docker cp "$pg:/tmp/extension.deb" "$out/$deb"
(
    cd "$out"
    sha256sum "$src" "$deb" performance.md performance.json > SHA256SUMS
    sha256sum -c SHA256SUMS
)
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    printf 'tag=v%s\n' "$package" >> "$GITHUB_OUTPUT"
fi
