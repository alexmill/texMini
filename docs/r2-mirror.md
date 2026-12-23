# Hosting an Immutable TeX Live Snapshot on Cloudflare R2

texMini supports freezing a complete TeX Live `tlnet` snapshot (plus optional mirrored TinyTeX baseline archives) on Cloudflare R2 or any S3-compatible object store. Because `runtime_manifest.json` pins the snapshot's `tlpdb_sha256` directly, builds remain reproducible across annual TeX Live rollovers and long after remote GPG keys expire.

## Bucket layout

The `tl-2026.08` snapshot pairs TinyTeX 2026.08 with TeX Live 2026 database revision 81663. The suffix identifies the baseline release. The database digest identifies the exact package set.

```text
https://tmnet.alexmiller.phd/
└── snapshots/
    └── tl-2026.08/
        ├── tlnet/
        │   ├── tlpkg/texlive.tlpdb.xz
        │   ├── tlpkg/texlive.tlpdb
        │   └── archive/*.tar.xz
        └── tinytex/               # optional baseline runtime mirror
            ├── TinyTeX-1-darwin-v2026.08.tar.xz
            ├── TinyTeX-1-linux-x86_64-v2026.08.tar.xz
            ├── TinyTeX-1-linux-arm64-v2026.08.tar.xz
            ├── TinyTeX-1-linuxmusl-x86_64-v2026.08.tar.xz
            └── TinyTeX-1-windows-v2026.08.exe
```

## 1. Create the Cloudflare R2 bucket and custom domain

1. In the Cloudflare dashboard, create an R2 bucket (for example `texmini-tlnet`).
2. Attach your custom domain (for example `tmnet.alexmiller.phd`) to the bucket so objects are served publicly over HTTPS with zero egress fees.
3. Add an indefinite **Bucket Lock Rule** for the new snapshot prefix, including the trailing slash. This prevents overwrites and deletions. The HTTP cache policy alone cannot protect stored objects.
4. Create a short-lived R2 token with **Object Read & Write** scoped only to this bucket. Supply `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `RCLONE_CONFIG_R2_ENDPOINT` through the upload process environment. Keep them out of shell history, logs, and files. Configure the remaining rclone settings with

```bash
export RCLONE_CONFIG_R2_TYPE=s3 RCLONE_CONFIG_R2_PROVIDER=Cloudflare
export RCLONE_CONFIG_R2_ENV_AUTH=true RCLONE_CONFIG_R2_REGION=auto
export RCLONE_CONFIG_R2_NO_CHECK_BUCKET=true
```

## 2. Freeze and upload a snapshot

Choose a fresh `SNAPSHOT_ID` for each freeze. Stage the full `tlnet` tree for the baseline's release year and set `TLNET_DIR` to its path. Use the unversioned filenames that network installs request. CTAN also exposes revisioned aliases for the same archives. Uploading both would double storage. The script's `--source` rsync option excludes those aliases.

```bash
uv run python scripts/sync_tlnet_snapshot.py \
  --snapshot-id "$SNAPSHOT_ID" \
  --local-tlnet "$TLNET_DIR" \
  --r2-bucket texmini-tlnet \
  --uploader rclone \
  --public-base-url https://tmnet.alexmiller.phd \
  --mirror-tinytex-assets
```

Before uploading, the script compares both copies of the database, verifies the SHA-512 of every package, source and documentation archive, and checks the five TinyTeX SHA-256 pins. It copies the files with `Cache-Control: public, max-age=31536000, immutable` and updates `src/texmini/runtime_manifest.json` (preserving previous snapshot pins under `snapshots` when advancing `snapshot_id` so one texMini release continues to build historical `texmini.lock` files). Pass `--exclude-doc-src` to skip every `<pkg>.doc.tar.xz` and `<pkg>.source.tar.xz` archive in the rsync, verification and upload steps. TinyTeX installs with `option_doc 0` and `option_src 0`, so it never fetches them, and a snapshot shrinks to about 2.5–3 GB. Main and platform archives are still required and verified. Use `--manifest` with a temporary copy to test a candidate before switching the packaged manifest. Revoke the upload token after checking the remote objects.

### Aligning canonical annual freezes with TUG `tlnet-final`

For canonical annual TeX Live freezes, sync directly from TUG's permanent `tlnet-final` historic archive (`--source rsync://tug.org/historic/systems/texlive/<YEAR>/tlnet-final/`). Because TUG preserves each year's `tlnet-final` indefinitely, any hosted Cloudflare R2 mirror acts as a fast, replaceable CDN cache rather than a single point of failure—and any lockfile pinned to that freeze can be replayed directly from a TUG mirror via `TEXMINI_REPOSITORY` or from a local archival bundle.

## 3. Testing a self-hosted mirror & fallback mirrors

Override the primary repository at runtime without rebuilding texMini, or configure comma-separated fallback mirrors (every fallback is verified against the exact same `tlpdb_sha256` and SHA-512 container checksums):

```bash
TEXMINI_REPOSITORY=https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet \
TEXMINI_FALLBACK_REPOSITORIES=https://backup-mirror.example.org/snapshots/tl-2026.08/tlnet \
  texmini --locked --reproducible paper.tex
```

Snapshot entries in `runtime_manifest.json` also accept an optional `"fallback_repositories": ["https://..."]` list for built-in mirror failover. If the primary mirror returns an HTTP error, times out, or serves corrupted bytes that fail digest verification, texMini rejects the bad response and tries each fallback mirror in order (while `--offline` / `--bundle` refuses all network fetches immediately).

For long-term deposits that must outlive any mirror, export a project's locked closure with `texmini bundle`; its layout mirrors this bucket (`tlnet/` and `tinytex/`). See [Archival Bundles](archival-bundles.md).
