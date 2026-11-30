# Security policy

Report a vulnerability privately through GitHub. Include the Metadata Editor and Jellyfin versions, relevant authentication and deployment settings, and reproduction steps using synthetic data where possible. Keep credentials, cookies, headers with secret values, private addresses, audit logs, databases, and backups out of public issues and attachments. [Report a vulnerability](https://github.com/KTV02/Jellyfin-Metadata-Editor-Plugin/security/advisories/new)

The current preview receives security fixes. Ordinary users need an explicit editor grant and the plugin rechecks their Jellyfin visibility before dispatch. Review records and audit data can contain media metadata. Keep the Jellyfin program data directory and offline backups accessible only to the server and its operators. See the [administration guide](docs/plugin-installation.md) and [verification record](docs/plugin-verification.md) for operational limits.
