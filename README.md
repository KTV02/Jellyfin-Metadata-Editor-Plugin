# Metadata Editor for Jellyfin

Give ordinary Jellyfin users permission to edit metadata in selected libraries. Users sign in with their Jellyfin accounts. Administrators decide who can browse, edit or review changes. The editor keeps a history and offers **Revert** for eligible changes.

## Install the 1.0.2.0 preview

This release was fully qualified on **Jellyfin Server 12.2.0 on native Debian 13 ARM64**. You need a Jellyfin administrator account, an ordinary account for testing, and Jellyfin Web served over HTTPS with a trusted certificate.

1. In Jellyfin Web, open **Dashboard → Plugins → Repositories**, add a repository named **Metadata Editor**, and enter this URL:

   ```text
   https://raw.githubusercontent.com/KTV02/Jellyfin-Metadata-Editor-Plugin/main/manifest.json
   ```

2. Open **Catalog → Metadata Editor**, select **1.0.2.0** and install it. Jellyfin lists the plugin as **Restart** under **My Plugins** until you restart the server, so restart Jellyfin now.
3. Open **Dashboard → Plugins → My Plugins → Metadata Editor** and select **Settings**. The setup check there inspects your connection and server. It tells you when Jellyfin sees the connection as plain HTTP, and if a reverse proxy or Tailscale Serve already provides HTTPS it offers to add that proxy to Jellyfin's **Known Proxies** and restart Jellyfin for you. When it reports **HTTPS works**, open **Manage editor access and state**, select **Jellyfin credentials over HTTPS**, make sure editor sign-in and editing is enabled, and save settings. **Editor HTTPS origin** can stay empty unless you want to restrict sign-in to one address.
4. Under **User grants**, choose your ordinary Jellyfin user, select **editor**, and select one library that user can access. Save the grant. An empty library selection permits all supported libraries visible to that user.
5. Copy **Open Metadata Editor** and sign in there with the ordinary account. Open an item in the permitted library, change a supported field and save. For a test with an immediate result, choose a field that the configured policy allows without review. Find the edit in the item's **History**, select **Revert**, and confirm.

See the [installation and administration guide](docs/plugin-installation.md) for a manual installation, HTTPS and reverse proxies, review policy, migration, backup, rollback and removal.

## Downloads and compatibility

- [GitHub prerelease](https://github.com/KTV02/Jellyfin-Metadata-Editor-Plugin/releases/tag/plugin-v1.0.2.0)
- [Plugin ZIP](https://github.com/KTV02/Jellyfin-Metadata-Editor-Plugin/releases/download/plugin-v1.0.2.0/metadata-editor_1.0.2.0.zip)
- [SHA-256 file](https://github.com/KTV02/Jellyfin-Metadata-Editor-Plugin/releases/download/plugin-v1.0.2.0/metadata-editor_1.0.2.0.zip.sha256)

Save both files in the same directory and run `sha256sum -c metadata-editor_1.0.2.0.zip.sha256`. The expected SHA-256 is `089a9c96b45fa76528ea31c165be3431469801df860c1b9265b7781e7719f67e`. Jellyfin uses the manifest's MD5 field for its catalog compatibility check.

The official Jellyfin 12.2 ARM64 image's userland was exercised in an isolated chroot. Docker Engine and Compose lifecycle, native x86-64, and live Tailscale Serve remain unverified. The plugin runtime permits Linux ARM64 and x86-64 on exactly Jellyfin 12.2.0. Later Jellyfin versions may show the catalog entry because the catalog ABI is a minimum, but they are outside the runtime gate. See the [verification record](docs/plugin-verification.md) for coverage and reproduction commands.

## Editing limits

Grants combine with Jellyfin's current item visibility. The plugin supports scoped fields and artwork, a review queue, and bounded operations for movie identification, movie or episode refresh, and season refresh of existing eligible episodes. For provider results it copies supported unlocked fields and excludes provider tags, cast and shared people, episode placement, hosted extras, alternate versions, and automatic child discovery. Whole-series refresh and multi-version edits belong in Jellyfin's administrator tools. Provider metadata undo restores supported fields. Provider artwork replacement and recursive changes have no plugin undo.

The plugin stores editor state, review requests, audit records, and retained artwork in Jellyfin's private data directory. Keep that state and backups private. Use [private vulnerability reporting](SECURITY.md) for security issues.

## Source and license

Build with Python 3.11+ and .NET SDK 10.0.404 by running `python3 plugin/package.py`. The plugin project embeds the shared frontend from `app/static/`. The standalone Python source is included for migration and regression tests. This prerelease distributes the server plugin under the [MIT License](LICENSE).
