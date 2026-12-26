# AUR packaging

This directory contains the Arch User Repository package metadata for `mebtty`.

`mebtty` installs the prebuilt Linux amd64 executable from GitHub Releases and a systemd service. The service runs as root so MebTTY can authenticate local users with PAM and drop terminal sessions to the selected user's uid/gid. Fresh installs do not enable or start the service automatically. If MebTTY is running during an upgrade, wait until pacman or your AUR helper returns to the shell prompt, then run `sudo systemctl restart mebtty.service` to load the new version. Restarting closes active web terminals, including the one that launched the upgrade.

Remote release sources that can change between versions, such as `mebtty.service`
and `LICENSE`, must use versioned local source names in `PKGBUILD`. This prevents
`makepkg`/AUR helpers from reusing a cached file from an older release and then
failing checksum validation during upgrades.

After installing, adjust the PAM service in `/etc/mebtty/mebtty.env` if your system needs a service other than `login`:

```bash
MEBTTY_PAM_SERVICE=login
```

The built-in file browser uses the active PAM-authenticated terminal user's Linux permissions, not the systemd service account's permissions. It opens in the terminal's working directory or login user's home; the home icon opens `/` unless `MEBTTY_BROWSE_ROOT` in `/etc/mebtty/mebtty.env` defines a narrower boundary.

Start the service manually after installation:

```bash
sudo systemctl enable --now mebtty
sudo systemctl status mebtty
```

Common paths:

| Path | Purpose |
| ---- | ------- |
| `/usr/bin/mebtty` | Installed executable |
| `/etc/mebtty/mebtty.env` | Environment configuration |
| `/var/lib/mebtty/mebtty.db` | SQLite database |
| `/var/lib/mebtty/uploads` | Uploaded files and avatars |
| `/var/lib/mebtty/plugins` | Installed third-party plugins |

After changing `/etc/mebtty/mebtty.env`, restart the service:

```bash
sudo systemctl restart mebtty
```

## Local test

From the repository root:

```bash
./pkg/aur/test-aur-package.sh
```

The script copies the AUR files to a temporary directory, generates `.SRCINFO`, and builds the package with `makepkg`. If `makepkg` is not available locally, it falls back to an Arch Linux Docker container.

## Release workflow

The GitHub release workflow rewrites `pkgver` and checksums for the tagged release, generates `.SRCINFO`, creates an AUR source archive, and can publish to AUR when the required secrets are configured.

Required secrets for AUR publishing:

- `AUR_SSH_PRIVATE_KEY`: SSH private key with access to `aur@aur.archlinux.org:mebtty.git`

If this secret is not configured, the workflow still builds and uploads the AUR source archive to the GitHub Release. AUR commits use `haruto <mill413@outlook.com>` as the author identity.

Development prerelease tags ending in `.dev` build release assets but skip AUR publishing.
