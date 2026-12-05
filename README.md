# arr-multiseason-upgrade

Makes **multi-season packs** (`Show.S01-S09...`) actually work in Sonarr v4 (import every season, and grab such
packs when whole seasons are missing), and keeps Sonarr and Radarr **upgrading until a file in your language** exists. Talks to the apps over their API only: no access to your media or
download folders needed. One small Python script, standard library only.

## Why

- **Language upgrades.** "Cutoff Unmet" (and tools built on it) only looks at quality, not at language or custom
  format score. Once an English 720p file meets the quality cutoff it is never searched again, so the release in your
  language is only found if RSS happens to catch it. The `upgrade` job searches a few such items per run, least
  recently searched first. A season finale in your language often only comes out inside a season pack, which Sonarr
  won't grab while the other episodes already meet the cutoff; for finales the job grabs that pack.
- **Multi-season import.** Sonarr ties a multi-season release to its first season only: S01 gets imported, the other
  seasons are ignored and later deleted with the download ("remove completed downloads"). The `import` job waits until
  Sonarr is done with the download, then imports the remaining seasons via manual import, per season subfolder.
  It never replaces a good file: it only fills missing episodes, or (with `LANGUAGE`) replaces a file that is not in
  your language with one that is. Files Sonarr rejects (samples, unknown episodes) are skipped.
- **Multi-season grab.** Sonarr never grabs multi-season packs by itself ("Multi-season releases are not
  supported"). The `grab` job looks for series with at least two seasons mostly missing (or not in your language),
  runs one season search, and grabs the best pack that covers them, as long as at least half of the pack's episodes
  are wanted (a few missing episodes never pull a 30-season pack) and the only rejections come from Sonarr's
  multi-season handling (quality, custom format minimum, "already in queue" etc. still block it). A pack is never
  grabbed twice.

## Run

```yaml
services:
  arr-multiseason-upgrade:
    image: ghcr.io/bgabor997/arr-multiseason-upgrade:1
    restart: unless-stopped
    environment:
      SONARR_URL: http://sonarr:8989
      SONARR_API_KEY: xxx
      RADARR_URL: http://radarr:7878  # optional, used by the upgrade job only
      RADARR_API_KEY: xxx
      LANGUAGE: Hungarian
      LANGUAGE_AUDIO: hun
      RELEASE_REGEX: (?<![a-z])hun(?![a-z])
      QUALITY_PROFILE_REGEX: ^Hungarian
      UPGRADE_ENABLED: "true"
      GRAB_ENABLED: "true"
      DISCORD_WEBHOOK_URL: https://discord.com/api/webhooks/...  # optional
      DRY_RUN: "true"  # first look at the log, then remove
    volumes:
      - ./data:/data  # state: what was searched/imported/grabbed (runs as uid 65534, make it writable)
```

Try it once without the loop: `docker run --rm -e ... ghcr.io/bgabor997/arr-multiseason-upgrade --once`.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `SONARR_URL`, `SONARR_API_KEY` | | Sonarr. Needed for import and grab. |
| `RADARR_URL`, `RADARR_API_KEY` | | Radarr, optional, upgrade job only. |
| `LANGUAGE` | empty | Language name as Sonarr/Radarr shows it, e.g. `Hungarian`, `German`. Empty: the import only fills missing episodes, grab only counts missing episodes, upgrade is not possible. |
| `LANGUAGE_AUDIO` | empty | Audio track code (from media info) that also counts as `LANGUAGE`, e.g. `hun`. Catches files tagged `Unknown`. |
| `RELEASE_REGEX` | empty | Case-insensitive regex a release title must match to be grabbed as a pack, e.g. `(?<![a-z])ger(?![a-z])`. A file whose scene name matches also counts as `LANGUAGE` (badly tagged mkv). Empty: any pack can be grabbed, finale season packs are off. |
| `QUALITY_PROFILE_REGEX` | empty (all) | Only series/movies on quality profiles whose name matches. |
| `INTERVAL` | `600` | Seconds between runs (import runs every time). |
| `DRY_RUN` | `false` | Log only, change nothing. |
| `DISCORD_WEBHOOK_URL` | empty | If set, a Discord message after `NOTIFY_AFTER` failed runs in a row, and one when it recovers. |
| `NOTIFY_AFTER` | `3` | Consecutive failed runs before the alert (a nightly app restart costs one run). |
| `UPGRADE_ENABLED` | `false` | Language upgrade job. Needs `LANGUAGE`. |
| `UPGRADE_INTERVAL` | `86400` | Seconds between upgrade runs. |
| `UPGRADE_EPISODES`, `UPGRADE_MOVIES` | `20`, `10` | Items searched per upgrade run (spares your indexers). |
| `IMPORT_ENABLED` | `true` | Multi-season import job (Sonarr). |
| `DOWNLOADS_PATH` | `/downloads/` | Download client save path as **Sonarr** sees it; packs are found below it. |
| `IMPORT_DAYS` | `14` | Grabs older than this are ignored. |
| `GRAB_ENABLED` | `false` | Multi-season grab job (Sonarr). |
| `GRAB_INTERVAL` | `86400` | Seconds between grab runs. |
| `GRAB_PER_RUN` | `5` | Series searched per grab run (one season search each). |
| `GRAB_MIN_SHARE` | `0.5` | Share of a season / of a pack's episodes that must be wanted. |
| `STATE_FILE` | `/data/state.json` | State file. |

## Versions

Every release is a git tag `vX.Y.Z` with a [GitHub release](../../releases) and the image tags `X.Y.Z`, `X.Y` and `X`.
`latest` is the newest build of `main`. Pin `X` (e.g. `:1`) to get fixes without breaking changes.

## Notes

- Sonarr copies instead of hardlinking when the download and the library are on different file systems (or NFS):
  a big pack import can take hours. Only one import runs at a time.
- Tip for language upgrades: put the language custom format at a high score and set "Upgrade until custom format
  score" in the profile; this tool only makes sure the search happens.
- Tested against Sonarr 4.0 and Radarr 6.

## License

MIT
