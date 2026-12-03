# Install Metadata Editor for Jellyfin

The plugin adds an editor at `/MetadataEditor/` on the Jellyfin server. Users sign in with their Jellyfin account and need a separate editor grant. Administrators manage grants with their Jellyfin Web session.

The runtime permits Jellyfin **12.2.0 on Linux ARM64 or x86-64**. The official image uses the tag `jellyfin/jellyfin:12.2` for this server release. Check the [verification record](plugin-verification.md) for tested platforms and deployment methods. The archive contains a managed .NET 10 assembly that uses Jellyfin's runtime, SQLite and SkiaSharp. The catalog can display packages on later Jellyfin versions because its ABI value is a minimum. Full qualification covers native Debian 13 ARM64 only. The official ARM64 image userland was exercised in an isolated chroot. Docker Engine and Compose, native x86-64, live Tailscale Serve and later Jellyfin runtimes are unverified.

## Install from the public catalog

In Jellyfin Web, go to **Dashboard → Plugins → Repositories** and add a repository named **Metadata Editor**. Use this URL:

```text
https://raw.githubusercontent.com/KTV02/Jellyfin-Metadata-Editor-Plugin/main/manifest.json
```

Under **Catalog**, open **Metadata Editor**, select **1.0.3.0** and install. Jellyfin shows the plugin with status **Restart** until the server restarts. Restart Jellyfin, then open the plugin under **My Plugins** and select **Settings**. The setup check on that page reports whether Jellyfin sees your connection as HTTPS and lists the remaining steps. Follow **Manage editor access and state** once it reports **HTTPS works**.

The **Repository** link that Jellyfin shows for an installed plugin is the catalog manifest URL, so it opens `manifest.json`. That is expected. The project page is linked above. [Prerelease](https://github.com/KTV02/Jellyfin-Metadata-Editor-Plugin/releases/tag/plugin-v1.0.3.0)

## Install the archive manually

Download the ZIP and its matching SHA-256 file to the same directory. The expected SHA-256 is `ece886363d89070b6d2c8f2d078926d420664c2cdff5655a039e2f36334e58dc`. [Plugin ZIP](https://github.com/KTV02/Jellyfin-Metadata-Editor-Plugin/releases/download/plugin-v1.0.3.0/metadata-editor_1.0.3.0.zip) · [SHA-256 file](https://github.com/KTV02/Jellyfin-Metadata-Editor-Plugin/releases/download/plugin-v1.0.3.0/metadata-editor_1.0.3.0.zip.sha256)

1. Find the server version in **Dashboard → General** and the program data directory in the startup log. Native Debian installations commonly use `/var/lib/jellyfin`. The official container commonly uses `/config`. Inside a container, identify the matching persistent host mount before copying the files. [Jellyfin configuration](https://jellyfin.org/docs/general/administration/configuration/) · [Official container](https://jellyfin.org/docs/general/installation/container/)
2. Verify the SHA-256 file beside the zip. Stop Jellyfin, then extract into a new versioned directory under its program data `plugins` folder. Use the Jellyfin service account or the UID and GID configured on the official container. The runtime must be able to read the directory and write below its program data root.

   ```sh
   sha256sum -c metadata-editor_1.0.3.0.zip.sha256
   jf_data=/var/lib/jellyfin
   install_dir="$jf_data/plugins/Metadata Editor_1.0.3.0"
   mkdir -p "$jf_data/plugins"
   mkdir "$install_dir"
   unzip metadata-editor_1.0.3.0.zip -d "$install_dir"
   ```

   For a bind-mounted official container, set `jf_data` to the host directory mounted at `/config`. For a named volume, use the commands below.
3. Start Jellyfin and open **Dashboard → Plugins → My Plugins → Metadata Editor** on HTTPS. The startup log should show `Loaded plugin: Metadata Editor 1.0.3.0`. Select **Settings** for the setup check, then follow **Manage editor access and state** to open administration. [Jellyfin plugin installation](https://jellyfin.org/docs/general/server/plugins/)

To build the two-file zip from source, run `python3 plugin/package.py` with Python 3.11+ and .NET SDK 10.0.404. Set `DOTNET` if the executable is outside PATH. Output defaults to `plugin/dist/`. For a private catalog, add `--base-url https://artifacts.example.org/jellyfin --output /path/to/private-artifacts`. Serve the generated manifest and unchanged zip together over HTTPS trusted by Jellyfin, then add the manifest URL in **Dashboard → Plugins → Repositories**. The catalog uses Jellyfin's compatibility checksum. Check the SHA-256 out of band.

### Install into a Docker named volume

A Compose service named `jellyfin` can mount a named volume declared under top-level `volumes:` as `jellyfin_config:/config`. The pinned multi-architecture image reference is `jellyfin/jellyfin:12.2@sha256:357724bf0ae27a672c7cbaa899db2d9abeb13dbd8657ccce750258a4c059d037`.

Run this block with the existing Jellyfin service running, from the directory where you normally run Compose and where you have placed the zip and SHA-256 file. It finds the actual Docker volume name, including any Compose prefix, and uses the service's image and configured user to install the two files while Jellyfin is stopped. Substitute the service name if yours differs.

```sh
(
  set -eu
  archive=metadata-editor_1.0.3.0.zip
  sha256sum -c "$archive.sha256"
  container=$(docker compose ps -q jellyfin)
  image=$(docker inspect --format '{{.Image}}' "$container")
  jf_user=$(docker inspect --format '{{.Config.User}}' "$container")
  jf_volume=$(docker inspect --format '{{range .Mounts}}{{if and (eq .Destination "/config") (eq .Type "volume")}}{{.Name}}{{end}}{{end}}' "$container")
  test -n "$jf_volume"
  stage=$(mktemp -d)
  trap 'rm -rf -- "$stage"' EXIT
  unzip "$archive" -d "$stage"
  chmod a+rx "$stage"
  chmod a+r "$stage/Jellyfin.Plugin.MetadataEditor.dll" "$stage/meta.json"
  docker compose stop jellyfin
  docker run --rm --network none --user "${jf_user:-0}" --entrypoint /bin/sh \
    --mount "type=volume,src=$jf_volume,dst=/config,volume-nocopy" \
    --mount "type=bind,src=$stage,dst=/plugin-archive,readonly" \
    "$image" -ec '
      install_dir="/config/plugins/Metadata Editor_1.0.3.0"
      umask 022
      mkdir -p /config/plugins
      mkdir "$install_dir"
      cp /plugin-archive/Jellyfin.Plugin.MetadataEditor.dll /plugin-archive/meta.json "$install_dir/"
    '
  docker compose start jellyfin
)
```

For a container started with `docker run`, set `container` to its name and use `docker stop "$container"` and `docker start "$container"` in the same block. Check the startup log and finish setup as in step 3. If the copy fails, Jellyfin stays stopped. Check the volume permissions and inspect the new versioned directory before retrying.

## Set up sign-in and grants

Once the Jellyfin plugin settings report **HTTPS works**, the **Share the editor link** section shows the full editor URL. Use **Copy link** to share it with granted users. The address uses the configured Editor HTTPS origin when set and includes the Jellyfin Base URL.

Use Jellyfin Web over HTTPS, with a certificate the browser trusts. Sign in as a current server administrator on that origin. In the plugin administration page:

1. Open **Settings** to choose your sign-in policy. Use **Jellyfin credentials over HTTPS** for direct LAN, a normal reverse proxy, or Tailscale used as transport only. Use **verified Tailnet identity** after configuring the private gateway below.
2. To limit sign-in to one HTTPS address, set **Editor HTTPS origin**. **Use this address** fills in the current scheme, host, and optional port. Leave the field blank if you deliberately allow multiple HTTPS origins. The shared editor link includes your Jellyfin Base URL.
3. **Review policy** controls which operations require a reviewer. Provider changes from editors always require review. **Advanced settings** groups session, refresh, artwork, queue, and retention limits.
4. Open **User access** and search for the Jellyfin account. Choose **Viewer**, **Editor**, or **Reviewer** using the descriptions on the page. Select specific libraries or explicitly choose **All visible libraries**, which includes any supported library the user gains access to later. Save the grant. For an imported grant, confirm the role, library scope, and identity settings before saving.
5. Use **Copy link** to share the editor address or **Open editor** to test it with the granted account. Administration remains available while editor sign-in is paused.

Use **Audit log** to browse edits, sign-in events, and administration activity. Expand an event to inspect its details. **Maintenance** provides audit verification and a manual retention cleanup.

The plugin offers movie identification, movie or episode refresh, and refresh of a season with its existing authorized episodes. It uses the first configured remote metadata provider that returns a result, copies supported unlocked fields, and fills missing primary artwork or replaces it when selected and an allowed source is available. It excludes provider tags, cast, episode placement, shared people, hosted extras, alternate versions and automatic child discovery. Use Jellyfin's administrator tools for whole-series provider refresh and multi-version edits. Reviewers see the requested provider IDs, refresh mode, primary artwork choice and episode count before approving. Provider metadata undo restores supported fields. Provider artwork replacement and recursive changes have no plugin undo.

## Choose an HTTPS deployment

The plugin's **Settings** page in the Jellyfin dashboard checks this for you. It compares the address in your browser with what Jellyfin receives. If your browser uses HTTPS but Jellyfin sees plain HTTP from a proxy that sends `X-Forwarded-Proto: https`, the page offers to add that proxy's address to **Known Proxies** and restart Jellyfin. It asks before changing anything, because trusting a proxy also makes Jellyfin accept that proxy's client address headers. If the proxy does not send the header, or Jellyfin already serves HTTPS on another port, the page shows the specific next step. Opening the editor or administration page over plain HTTP shows a short explanation with a link to this check.

### Direct LAN without Tailscale

Use a LAN DNS name that your devices resolve to Jellyfin. Obtain a certificate for the name that all clients trust, for example through an existing internal CA. Install the CA on each client when using an internal CA. Under Jellyfin **Dashboard → Networking**, enable HTTPS and point Jellyfin at a service-readable PKCS#12 certificate and its password. Restart Jellyfin and open the HTTPS port shown in Networking, commonly `https://media.example.org:8920`. With the official container, mount the certificate read-only inside the container and publish the HTTPS port to the intended LAN interface. Test the new address before migrating grants. Keep network access limited to the LAN if remote access is unnecessary. [Jellyfin networking](https://jellyfin.org/docs/general/networking/)

### HTTPS reverse proxy with or without Tailscale

Use the public HTTPS address of your existing Jellyfin proxy. The bundled [nginx example](../deploy/jellyfin-plugin-nginx.conf.example) preserves the Base URL and overwrites scheme, host and client forwarding headers. With Caddy, adapt its Jellyfin example to preserve the incoming path. Add the exact proxy source address that Jellyfin sees to **Known Proxies** and restart. Keep the backend socket or HTTP port reachable only by the proxy and local administrators. Native same-host deployments can bind the backend to loopback. For Docker, a proxy on the same private Docker network can use the Jellyfin service name. A trusted host-side proxy can instead use a loopback-only publication such as `127.0.0.1:8096:8096`. In that case Jellyfin may see the Docker bridge gateway as the peer. Verify the address in your topology and trust only that address. Forward a single trusted client IP and set the upstream host to the public host and nondefault port where applicable. Avoid client-controlled forwarding headers and broad trusted-proxy ranges.

To serve `/jellyfin/`, set Jellyfin's Base URL to `/jellyfin` and preserve that prefix all the way through the proxy. Use the same base path in Jellyfin Web and the editor links. If a proxy returns 413 on an artwork upload, match the proxy's request-size limit to your chosen Advanced upload settings. [Jellyfin reverse proxy](https://jellyfin.org/docs/general/post-install/networking/reverse-proxy/) · [Caddy example](https://jellyfin.org/docs/general/networking/caddy/)

### Tailscale for HTTPS transport

Users can open the ordinary HTTPS address over Tailscale, or you can use Tailscale Serve to terminate HTTPS for a private Jellyfin address. If Serve proxies directly to Jellyfin, apply the same trusted-proxy and backend isolation rules. Allow the relevant traffic in your tailnet policy. Keep editor sign-in set to **Jellyfin credentials over HTTPS** and leave Tailnet login bindings empty. Membership or device reachability on its own does not confer any editor permissions. [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)

### Optional strict Tailnet identity

Strict mode applies to all editor users. It requires valid Jellyfin credentials, a grant that lists the exact Tailscale login, and a trusted identity on every editor request. The same bound identity must be present on subsequent requests using the session. A pending request made in strict mode carries its authenticated requester binding in private plugin state. If that binding is missing or has been removed from the requester's grant, the request must be submitted again before approval. Tagged devices without user identity and Funnel clients cannot use strict editor sign-in. Jellyfin's native administrator administration page still uses a human Jellyfin Web session over HTTPS.

This setup requires a dedicated private gateway between Tailscale Serve and Jellyfin. The plugin cannot verify a bare Tailnet identity header on an ordinary HTTP connection. The [strict nginx example](../deploy/jellyfin-plugin-tailnet-nginx.conf.example) listens on a Unix socket in a directory accessible to the trusted local service accounts only. Use a mode-0700 directory created on each boot and keep the gateway listener private. Adapt the upstream address for native Jellyfin or an official container's private backend. Ensure that Jellyfin trusts only that proxy's upstream address and that the proxy-to-Jellyfin path is local, private, or itself authenticated and encrypted.

1. In the private editor state directory, create `tailnet-proxy.key` with a single 64-hex-character value generated by `openssl rand -hex 32`. Set mode 0600 and ownership to the Jellyfin service user. Install the same value in the root-readable nginx include shown in the example as the value of `proxy_set_header X-JME-Tailnet-Proxy`. Keep the value out of client responses, logs and deployment files shared with users. Rotate the two copies together and disable editor sign-in during rotation.
2. Configure Tailscale Serve to forward its private HTTPS endpoint to that Unix socket, for example `tailscale serve --bg unix:/run/jme-tailnet/jellyfin.sock`. Use Serve as the sole source for this listener. The gateway must overwrite the proof header and pass only the identity set by Serve. Clear both headers on any ordinary proxy route. Apply Tailnet access rules for the users and devices that should reach the Serve address.
3. Enter the exact Serve HTTPS origin in editor settings and select verified Tailnet identity. Fill the intended Tailnet login on every grant. Test success with a user-owned Tailnet device and failure from an ordinary connection or a different bound user. The fixture validates the gateway protocol with synthetic identity. Test the actual Serve and proxy combination before deploying strict mode. [Tailscale Serve CLI](https://tailscale.com/docs/reference/tailscale-cli/serve) · [Serve header handling](https://github.com/tailscale/tailscale/blob/main/ipn/ipnlocal/serve.go)

## Disable, back up and roll back

Turning off **Enable Metadata Editor** invalidates existing editor sessions and interrupts further dispatch even during provider work. **Revoke access** does the same for a grant. Saving settings or changing a participant's grant can also interrupt an active command. Jellyfin work already in progress can still finish. If the audit shows a partial or interrupted operation, inspect the affected items in Jellyfin before retrying.

Stop Jellyfin before making or restoring a backup. Use the Jellyfin service user, or the equivalent filesystem UID for a Docker volume. Backups include the selected plugin directory, initialized editor database and artwork, and the plugin's optional settings. A strict gateway key lives in that private state. Store the backup accordingly. Keep a separate backup of Jellyfin and its media to restore any media metadata or artwork that changed after the snapshot.

```sh
plugin/rollback.py --server-stopped --program-data /var/lib/jellyfin \
  backup /path/to/private/metadata-editor-before-update --version 1.0.3.0

plugin/rollback.py --server-stopped --program-data /var/lib/jellyfin \
  restore /path/to/private/metadata-editor-before-update

plugin/rollback.py --server-stopped --program-data /var/lib/jellyfin \
  restore /path/to/private/metadata-editor-before-update --apply
```

Set `--version` to the installed plugin version when making the backup. Restore verifies the backup hashes and SQLite integrity, parks the installed Metadata Editor files under the printed private recovery directory and activates the backed-up version. If interrupted during restore, keep Jellyfin stopped and use the printed recovery directory to reconcile the parked and live paths. After startup, verify the plugin version, editor sign-in, current settings and the audit chain. To remove the plugin, use Jellyfin **My Plugins** and restart. Its state remains on disk for reinstall.

## Import standalone state

1. Export `GET <base>/MetadataEditor/admin/state` with a current administrator's Jellyfin Web authentication. Save the result privately as `target-inventory.json`.
2. Stop the standalone writer and copy its `editor.sqlite3` and `artwork-history/`. Keep that source copy. Stop Jellyfin. If it already has initialized editor state, back it up and move it aside before creating the new import destination.
3. As the Jellyfin service account, verify then apply the import. Without `--apply`, the importer validates and prints the report.

   ```sh
   python3 plugin/import_standalone.py /path/to/stopped-standalone-copy \
     /var/lib/jellyfin/metadata-editor --inventory /path/to/target-inventory.json
   python3 plugin/import_standalone.py /path/to/stopped-standalone-copy \
     /var/lib/jellyfin/metadata-editor --inventory /path/to/target-inventory.json --apply
   ```

4. Start Jellyfin. Set the intended ingress and review policy before activating grants. **Every imported grant is withheld**, including grants with valid current IDs. The standalone environment held global identity and review policies that the database cannot reconstruct. For each grant, confirm the scope and identity policy explicitly, correct unavailable IDs as needed, then save. Legacy pending requests require resubmission. Existing plugin databases with a legacy import marker and no recorded legacy request boundary conservatively withhold all existing grants on upgrade, since those databases cannot distinguish legacy from subsequently added grants.
5. Verify the chain, then test a reviewer and ordinary user. Keep a single active writer. The importer preserves historical audit and optional retained artwork, and aborts when the chain is corrupt or a pending attachment is missing. Standalone environment, sessions, and service credentials stay outside the import.
