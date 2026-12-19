#!/usr/bin/env bash
# Build a committed revision. Only the new containers and temporary files are used.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
# Accept the legacy "build-number output-dir" invocation without using its number.
if [[ $# -eq 2 && "$1" =~ ^[0-9]+$ ]]; then
    shift
fi
[[ $# -eq 1 ]] || { echo "Usage: bash ci/check.sh OUTPUT_DIR" >&2; exit 2; }
commit=$(git rev-parse HEAD)
version=$(git show "$commit:sensor_compress.control" | awk -F"'" '/^default_version *=/ {print $2}')
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
out=$(realpath "$1")
mkdir -p "$out"
tmp=$(mktemp -d)
pg="sc-pg-$(basename "$tmp")"
mysql="sc-mysql-$(basename "$tmp")"
cleanup() {
    docker rm -f "$pg" "$mysql" >/dev/null 2>&1 || true
    rm -rf -- "$tmp"
}
trap cleanup EXIT
src="sensor_compress-$version.tar.gz"
deb="postgresql-18-sensor-compress_${version}_debian13-amd64.deb"
git archive --format=tar.gz --prefix="sensor_compress-$version/" "$commit" > "$out/$src"
tar -xzf "$out/$src" --strip-components=1 -C "$tmp"
python3 -B -m unittest discover -s "$tmp/ci" -p 'test_*.py' -v
docker run -d --name "$pg" --mount "type=bind,source=$tmp,target=/src,readonly" \
    -e EXT_VERSION="$version" postgres:18-trixie sleep infinity
docker run -d --name "$mysql" --network none \
    -e MYSQL_ROOT_PASSWORD="$(openssl rand -hex 30)" -e MYSQL_DATABASE=checks mysql:8.0
docker exec "$pg" bash /src/ci/pg18.sh
python3 "$tmp/ci/parity.py" "$pg" "$mysql"
docker cp "$pg:/tmp/extension.deb" "$out/$deb"
debian_version=$(docker exec "$pg" dpkg-deb --field /tmp/extension.deb Version)
(
    cd "$out"
    printf '{"commit":"%s","version":"%s","debian_version":"%s"}\n' \
        "$commit" "$version" "$debian_version" > build.json
    sha256sum "$src" "$deb" build.json > SHA256SUMS
    sha256sum -c SHA256SUMS
)
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    printf 'tag=v%s\n' "$version" >> "$GITHUB_OUTPUT"
fi
