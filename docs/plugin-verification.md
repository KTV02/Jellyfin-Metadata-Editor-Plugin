# Plugin verification record

Full qualification for this preview targets Jellyfin Server 12.2.0 on native Debian 13 ARM64.

The tested archive is `metadata-editor_1.0.1.0.zip`. Its SHA-256 is `ab37e79ca56f94e0f3502996889c23c7074c49603422cd693693b59e5ef545f2`. The archive contains the plugin assembly and `meta.json`.

Release 1.0.2.0 (`metadata-editor_1.0.2.0.zip`, SHA-256 `089a9c96b45fa76528ea31c165be3431469801df860c1b9265b7781e7719f67e`) adds the dashboard setup check, the plain-HTTP notice page and a catalog image. The release workflow built it on GitHub's Ubuntu x86-64 runner, so the assembly bytes differ from a local ARM64 build of the same commit. That exact released archive passed the native fixture below with manual installation, the synthetic provider and Chromium. A local build of the same commit also passed the private HTTPS catalog fixture, and both passed the standalone and migration tests. The fixture additionally checks the setup report over HTTPS, over plain HTTP and with a forwarded HTTPS header from a trusted loopback peer, its refusal for ordinary users, unauthenticated requests and API keys, the HTML notice on both editor pages over plain HTTP, and the rendered dashboard page in Chromium. A separate disposable server with an empty Known Proxies list behind a loopback TLS proxy that sends `X-Forwarded-Proto: https` reproduced the untrusted-proxy case. One click on the dashboard added the proxy to Known Proxies, restarted Jellyfin and the page then reported HTTPS. The other rows below describe the 1.0.1.0 qualification. 1.0.2.0 changes no editor, grant, storage or migration code.

Release 1.0.3.0 redesigns the administration page. The published ZIP has SHA-256 `ece886363d89070b6d2c8f2d078926d420664c2cdff5655a039e2f36334e58dc`. Its native ARM64 Chromium check covered the sign-in guidance, account search, an explicitly scoped grant, rejection of an empty selected-library grant, revocation confirmation, settings persistence, readable audit activity, and the Jellyfin dashboard setup check. The browser exercised all three administration sections at a 360-pixel viewport width. The release workflow passed 72 standalone tests and 4 migration and rollback tests.

Release 1.0.4.0 shows the shareable editor address on Jellyfin’s plugin settings page. The published ZIP has SHA-256 `94524e2b74a6aa7f659384a90c658ad595f5f30aeedf3aaf1ea8b2c3992560d1`. Chromium on native Jellyfin 12.2.0 ARM64 verified that the displayed address, editor link, and clipboard value include the Base URL and that the link honors a configured HTTPS origin. The release workflow passed all 76 Python tests.

## Test environment

The native fixture ran on Debian 13 ARM64 with Jellyfin Server `12.2+deb13` (runtime `12.2.0.0`), Jellyfin Web and packaged Jellyfin FFmpeg. It used separate temporary data, config, log, cache and synthetic media. A private Linux network namespace had only loopback enabled, including a generated HTTPS certificate and a loopback HTTPS catalog and gateway. Chromium used a new profile and trusted only the generated certificate's public key for the fixture. The fixture provider and metadata saver perform no external network requests.

The official ARM64 image `jellyfin/jellyfin:12.2` reported server `12.2.0`. Its index digest is `sha256:357724bf0ae27a672c7cbaa899db2d9abeb13dbd8657ccce750258a4c059d037`, and its Linux ARM64 manifest is `sha256:c2544f368e2e6c317832caebe96c375f5161b8ab73e2a041f6cf4af519d58805`. Skopeo fetched the image by manifest digest, and `umoci unpack --rootless` extracted it. The fixture used the official image's executable, libraries, web assets, FFmpeg and environment inside a rootless chroot with private mount, PID and loopback-only network namespaces. Python 3.13.5 and the OpenSSL CLI were installed in a private copy. The empty Base URL and `/fixture` runs both passed with their own writable scratch mounts at `/config` and `/cache`. They exercised restart, upgrade, rollback, disable, uninstall, reinstall and migration with persisted plugin data under `/config`. The documented offline helper's shell commands also copied the two exact archive files into a separate mounted `/config` using the official ARM64 filesystem.

## Coverage

| Area | Fixture checks |
|---|---|
| Installation and browser | Manual archive install, private HTTPS catalog serving the exact archive, Jellyfin base paths, editor login and reload in Chromium, all five movie tabs, secure HttpOnly cookie, admin verification and disabled reviewer review checkbox. |
| Boundaries | Ordinary accounts and human-only admin, current user/library/tag visibility, CSRF and origin checks, alternate-version and full-series rejection, non-TLS session and form rejection, no shared people or tag edits from provider results. |
| Provider and review | IMDb and title lookup, session-scoped opaque candidates, exact provider IDs, primary artwork replacement option, season episode count, per-item season dispatch and scoped attachment preview. |
| Interruption | Grant revocation during a blocked provider call and disable during a blocked recursive metadata write. Both take effect before the original command releases its mutation semaphore. Later items are skipped and audit records contain started and completed item counts. A fixture row left running across a restart becomes interrupted. |
| Sign-in transport | Direct TLS and an HTTPS fixture proxy for ordinary grants. Strict mode checks a provisioned proof, explicit login binding and the same identity on every session request. Approval requires the privately stored requester binding to match a current grant. The fixture checks removed and missing bindings, case-insensitive matching, and that the binding stays out of request and audit responses. The gateway uses test-only identities. Both example nginx configurations passed syntax checks with fixture-only paths. |
| Storage and migration | Pending artwork admission before storage, orphan cleanup while retaining pending references, audit verification, all imported grants withheld including v1 imports, confirmation and legacy resubmission. Offline restore checks fingerprints and preserves the superseded files. |
| Standalone | 72 existing Python tests and 4 importer/rollback tests. Python and C# both verify the imported anchored Unicode audit chain. |
| Later versions | Compilation against pinned 12.3.0 and 12.4.0 references. The runtime gate still permits 12.2.0 only. |

The Linux x86-64 manifest `sha256:da3cd1e48322a35e4b60f3d0a49fca2649e7acce90346dd6e42db777f94e3bbd` was pulled for a QEMU user-mode check. Jellyfin exited before startup because QEMU could not map `libhostfxr.so` on the 16 KiB-page ARM64 host. Native x86-64 remains unverified. Docker and Compose execution also remain unverified because the rootless Docker prerequisite check failed without `newuidmap`. The fixture leaves real Tailscale Serve, internet provider results, production certificate trust, playback/transcode telemetry, exhaustive field parity, and races with native Jellyfin scans and external plugin code outside its scope. All runs used synthetic data in private scratch space.

## Reproduce

```sh
export DOTNET=/path/to/dotnet
export NuGetAudit=false
PYTHONPATH=app python3 -m unittest discover -s tests -v
python3 -m unittest discover -s tests/plugin -p 'test_*.py' -v

out=$(mktemp -d)
python3 plugin/package.py --output "$out"
python3 plugin/package.py --output "$out" --build-version 1.0.1.1
"$DOTNET" build tests/plugin/provider/FixtureProvider.csproj -c Release
provider=tests/plugin/provider/bin/Release/net10.0/Jellyfin.MetadataEditor.FixtureProvider.dll
archive="$out/metadata-editor_1.0.1.0.zip"
(cd "$out" && sha256sum -c ./*.sha256)

unshare -Urn bash -c 'ip link set lo up && exec python3 -u tests/plugin/integration.py "$@"' -- \
  "$archive" --catalog --provider "$provider" --chromium /usr/bin/chromium \
  --migration --upgrade-archive "$out/metadata-editor_1.0.1.1.zip"

unshare -Urn bash -c 'ip link set lo up && exec python3 -u tests/plugin/integration.py "$@"' -- \
  "$archive" --provider "$provider" --base '' --migration \
  --upgrade-archive "$out/metadata-editor_1.0.1.1.zip"
```

The native process paths default to Debian's Jellyfin package paths. Use `--jellyfin`, `--ffmpeg` and `--web` for another native layout. Chromium requires Node.js with built-in WebSocket support. Restore NuGet dependencies and build the archive before starting the network-isolated fixture. Catalog installation additionally rebuilds the archive to verify exact bytes. `--keep` leaves private synthetic state and logs available for diagnosis.

To run from an official Jellyfin container, point the harness at a disposable Docker daemon. The image is tagged `12.2`. The harness builds a test image with Python and OpenSSL and checks the server's reported version. For each base path it uses a fresh pair of named volumes at `/config` and `/cache`, a read-only fixture mount, and container networking disabled. Run on native hardware to qualify that architecture.

```sh
export JME_FIXTURE_DOCKER_HOST=unix:///tmp/jme-docker/docker.sock
image=jellyfin/jellyfin:12.2@sha256:357724bf0ae27a672c7cbaa899db2d9abeb13dbd8657ccce750258a4c059d037
tests/plugin/qualify-container.sh "$image" "$archive" "$provider" linux/arm64 "$out/metadata-editor_1.0.1.1.zip"
tests/plugin/qualify-container.sh "$image" "$archive" "$provider" linux/amd64 "$out/metadata-editor_1.0.1.1.zip"

for version in 12.3.0 12.4.0; do
  "$DOTNET" build plugin/MetadataEditor.csproj -p:JellyfinVersion="$version" \
    --artifacts-path "$out/abi-$version"
done
```

## Security and recovery limits

- Provider lookups run inline. The plugin copies a bounded subset of values from enabled remote providers instead of invoking native full refresh. Native item refresh can process owned items and series can reconcile child records. Native single-item metadata services can update shared people. The plugin also gates alternate and owned videos before any repository save because native saves can propagate fields and create alternate records.
- The plugin rechecks current grant, scope and supported target immediately before dispatch. Disable and revoke cancel subsequent work and remove plugin sessions and matching Jellyfin device tokens. A native write already started can finish. The intent records uncertainty and is never replayed on restart. Native scans, installed third-party code and host writes share the server process and can still race with the editor.
- Imported and older-format requests require resubmission before approval. New artwork requests retain sanitized original bytes for review. A denial keeps an action identifier, status, and where available an actor ID and server-generated correlation ID. The plugin caps denial writes at 120 per hour per server process and excludes request bodies, target IDs, credentials and proxy headers. Requests rejected solely by Jellyfin's authentication middleware are recorded by the host, outside the plugin audit.
- Pending review expires after 30 days by default. Pending attachments count against a separate admission budget and stay pinned until decision or expiry. Manual and scheduled retention share the mutation semaphore. Retained audit artwork is subject to its own size cap. Purge removes unreferenced files without pruning pending attachments.
