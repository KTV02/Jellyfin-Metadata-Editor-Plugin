#!/usr/bin/env bash
# Use a disposable Docker daemon. No default context or production mounts.
set -euo pipefail
if [[ $# != 4 && $# != 5 ]]; then
    echo "Usage: $0 <official-image:tag-or-digest> <plugin.zip> <fixture-provider.dll> <linux/arm64|linux/amd64> [upgrade.zip]" >&2
    exit 2
fi
: "${JME_FIXTURE_DOCKER_HOST:?Set to the Unix socket of a disposable Docker daemon}"
case "$JME_FIXTURE_DOCKER_HOST" in
    unix:///tmp/*/*.sock | unix:///run/user/*/jme-*/*.sock) ;;
    *) echo "Use a dedicated fixture socket under /tmp or /run/user, never the system Docker socket." >&2; exit 2 ;;
esac
[[ "$4" == linux/arm64 || "$4" == linux/amd64 ]]
base=$1
archive=$(realpath "$2")
provider=$(realpath "$3")
platform=$4
repo=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d)
image="jme-qualification:${work##*.}"
volume_prefix="jme-qualification-${work##*.}"
volumes=()
docker_fixture() { env -u DOCKER_CONTEXT docker --host "$JME_FIXTURE_DOCKER_HOST" "$@"; }
cleanup() {
    if (( ${#volumes[@]} )); then
        docker_fixture volume rm "${volumes[@]}" >/dev/null 2>&1 || true
    fi
    docker_fixture image rm "$image" >/dev/null 2>&1 || true
    rm -rf -- "$work"
}
trap cleanup EXIT
# Stage only the fixture, backup/import support, and the binaries under test.
mkdir -p "$work/tests/plugin"
cp "$repo/tests/plugin/"{integration.py,migration_data.py} "$work/tests/plugin/"
mkdir "$work/plugin" "$work/app"
cp "$repo/plugin/"{rollback.py,import_standalone.py,schema.sql} "$work/plugin/"
cp -R "$repo/app/jme" "$work/app/"
cp "$archive" "$work/editor.zip"
cp "$provider" "$work/Jellyfin.MetadataEditor.FixtureProvider.dll"
upgrade=()
if [[ $# == 5 ]]; then
    cp "$5" "$work/upgrade.zip"
    upgrade=(--upgrade-archive /fixture/upgrade.zip)
fi

docker_fixture build --platform "$platform" --build-arg "JELLYFIN_IMAGE=$base" \
    -t "$image" -f "$repo/tests/plugin/Dockerfile.qualification" "$work"
for layout in root prefixed; do
    base_path=
    if [[ $layout == prefixed ]]; then
        base_path=/fixture
    fi
    config_volume="$volume_prefix-$layout-config"
    cache_volume="$volume_prefix-$layout-cache"
    volumes+=("$config_volume" "$cache_volume")
    docker_fixture volume create "$config_volume" >/dev/null
    docker_fixture volume create "$cache_volume" >/dev/null
    docker_fixture run --rm --network none --platform "$platform" \
        --mount "type=volume,src=$config_volume,dst=/config,volume-nocopy" \
        --mount "type=volume,src=$cache_volume,dst=/cache,volume-nocopy" \
        --mount "type=bind,src=$work,dst=/fixture,readonly" "$image" /fixture/editor.zip \
        --provider /fixture/Jellyfin.MetadataEditor.FixtureProvider.dll --official-image \
        --base "$base_path" --migration "${upgrade[@]}"
done
