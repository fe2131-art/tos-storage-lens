# Storage Lens for TerraMaster TOS

Storage Lens is an original, read-only storage usage analyzer built for
TerraMaster TOS 7. It answers the question every NAS owner eventually asks:
**what is using my storage, and what grew since I last checked?**

## Features

- Scans TOS shared folders that the NAS administrator authorizes.
- Folder usage treemap for a fast visual overview.
- Largest-files list across the selected shared folders.
- Folder table, file-extension totals, and scan error reporting.
- SQLite scan history stored in the application data directory.
- Growth ranking between the latest and previous completed scans.
- 26-language App Center description.
- Pure Python standard library backend and vanilla JavaScript frontend.
  No third-party runtime dependencies.

## Read-only by design

Storage Lens never deletes, moves, renames, or modifies scanned files.
It does not follow symbolic links, counts a hard-linked file once, skips
the TOS `#recycle` directory, and records permission errors instead of
changing folder permissions.

Sizes are apparent file sizes. They can differ from volume usage because
snapshots, compression, deduplication, RAID parity, sparse files, and
filesystem metadata are outside the shared-folder view.

## Permission setup

Storage Lens runs as the dedicated `storage-lens-fe2131art` application
user and opens inside TOS through the platform-authenticated WebUI proxy.
Before the first scan:

1. Open TOS shared-folder permissions.
2. Grant `storage-lens-fe2131art` **read-only** access to each shared
   folder you want to analyze.
3. Open Storage Lens from the TOS desktop, select the folders, and run a
   scan.

The application does not grant itself access and does not modify
shared-folder permissions. Folders without read access are shown as
inaccessible so the missing grant is visible.

## TOS integration

- Native TOS 7 Deb application, packaged separately for x86_64 and
  aarch64.
- Internal WebUI launch through the TOS platform proxy.
- Backend listens on `/var/api/storage-lens-fe2131art.sock` and requires
  the TOS `Cookie` plus matching `X-Csrf-Token` headers for API calls.
- Dedicated non-root application user and systemd sandboxing.
- Scan history persists in
  `/usr/local/storage-lens-fe2131art/data/history.sqlite3`.
- No Docker container, no external registry image, and no network access
  is required by the application.

## Development

Run the test suite:

```sh
python3 -m unittest discover -s tests -v
```

Build and verify both Deb packages:

```sh
python3 build_packages.py
python3 verify_packages.py
```

Package builds are deterministic: rebuilding the same sources produces
byte-identical `.deb` files.

For local development without TOS, serve the WebUI over HTTP and point the
scanner at explicit roots:

```sh
STORAGE_LENS_ROOTS=/path/to/shared \
python3 app/storage_lens.py \
  --http-host 127.0.0.1 --http-port 18126 \
  --data-dir ./local-data --webui-dir ./webui
```

## Support

Report problems and request features in the GitHub issue tracker:
https://github.com/fe2131-art/tos-storage-lens/issues

## License

MIT. See [LICENSE](LICENSE).
