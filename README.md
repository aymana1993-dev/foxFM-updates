# foxFM-updates
Fox FM updates: latest.json and APK releases for in-app auto-update

## latest.json

Current official release: **1.5.01** (versionCode 61) — `FoxFM-1.5.01.apk` (2,639,315 bytes, SHA-256 `b98cb0334c6648b9043ed2bc654b66b16fcab77707bf9e2f66dfa0a8ce8c4f98`) in release `v1.5.01`.

## catalog.json

Stations catalog for Fox FM (251 stations, revision 1797505200000, all stream URLs http), served without a token:

    https://raw.githubusercontent.com/aymana1993-dev/foxFM-updates/main/catalog.json

- Refreshed by `.github/workflows/sync-catalog.yml` from the fox-catalog worker (Cloudflare KV `fox-fm-radio-catalog`, key `stations`).
- Private vault with full history, docs and the same file at `catalog/catalog.json`: repo `aymana1993-dev/foxFM-vault` (docs/CATALOG.md).
- The app accepts a newer snapshot only when `revision` is greater than the current one; bump `revision` on any edit.
