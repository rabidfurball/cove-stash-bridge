# Developer notes

For people who want to change the bridge, check it against a new Cove version, or understand what it does
under the hood. End users only need the [README](../README.md).

> **Scope.** The bridge is a stopgap for existing Stash clients. If you are writing something new for Cove, use
> Cove's API directly: the bridge can only express what Stash's API can, and it depends on Cove internals that may
> change. Please do not treat it as an integration layer for new Cove tools.

## How it works

```
TV app  ──Stash GraphQL + media──▶  bridge  ──REST + media──▶  Cove
          (key in ApiKey header)              (Cove API token)
```

- `app/stash_schema/` is Stash's GraphQL schema (v0.31.1), unchanged, so types and nullability are exactly what
  clients expect. Root fields without a resolver answer `not supported by the Cove TV bridge`.
- `app/resolvers.py` implements the operations; `app/mapping.py` turns Cove objects into Stash shapes;
  `app/filters.py` translates Stash filters and sorts into Cove's; `app/saved_filters.py` does the same for saved
  filters, and defines the rows that exist only in the bridge.
- `app/media.py` proxies video, pictures and subtitles under the bridge's own address. Nothing is redirected to
  Cove, because clients send their key only to the server they were given and build some addresses themselves.
- `app/markers.py` and `app/marker_index.py`: Cove stores many short AI segments per tag. The bridge joins
  neighbouring segments of one tag into markers and keeps a small SQLite index (in the cache folder) so markers
  can be listed, filtered and counted across the library. AI markers get ids issued by the index, which survive a
  re-tag; markers made by hand keep their Cove segment id. Delete the index file and it is rebuilt.
- `app/activity.py` turns the app's periodic "save activity" calls into Cove playback intervals.
- `app/cove.py` is the Cove client with a small bounded cache. Cove checks its API token with bcrypt on every
  request (about a quarter of a second), so pictures are cached on disk and repeated lookups in memory.

Things the Android TV app requires, learned from its source and from testing:

- It asks for a count first and sends no list query when the count is 0, so counts must be right.
- A null in a field Stash declares non-null turns the whole answer into an error; the bridge fills such fields.
- The stream list must contain an entry labelled exactly `HLS`.
- It rebuilds scrub-thumbnail addresses itself as `<server>/scene/<name>`.
- The reported version must look like `vX.Y.Z` and be at least 0.30.0.
- It reads the configuration only when it starts or switches server.

## Coverage

77 of the 211 root operations in Stash's schema.

Queries (42): `allGalleries`, `allImages`, `allMovies`, `allPerformers`, `allSceneMarkers`, `allScenes`, `allStudios`, `allTags`, `configuration`, `findGalleries`, `findGallery`, `findGroup`, `findGroups`, `findImage`, `findImages`, `findJob`, `findMovie`, `findMovies`, `findPerformer`, `findPerformers`, `findSavedFilter`, `findSavedFilters`, `findScene`, `findSceneByHash`, `findSceneMarkers`, `findScenes`, `findScenesByPathRegex`, `findStudio`, `findStudios`, `findTag`, `findTags`, `jobQueue`, `latestversion`, `markerStrings`, `markerWall`, `plugins`, `sceneMarkerTags`, `sceneStreams`, `sceneWall`, `stats`, `systemStatus`, `version`

Mutations (35): `destroySavedFilter`, `galleryUpdate`, `groupCreate`, `groupUpdate`, `imageDecrementO`, `imageIncrementO`, `imageResetO`, `imageUpdate`, `metadataClean`, `metadataGenerate`, `metadataIdentify`, `metadataScan`, `performerCreate`, `performerUpdate`, `saveFilter`, `sceneAddO`, `sceneAddPlay`, `sceneDecrementO`, `sceneDeleteO`, `sceneDeletePlay`, `sceneIncrementO`, `sceneIncrementPlayCount`, `sceneMarkerCreate`, `sceneMarkerDestroy`, `sceneMarkerUpdate`, `sceneMarkersDestroy`, `sceneResetActivity`, `sceneResetO`, `sceneResetPlayCount`, `sceneSaveActivity`, `sceneUpdate`, `studioCreate`, `studioUpdate`, `tagCreate`, `tagUpdate`

Deliberately refused: deleting or merging library items, bulk updates, file operations, scrapers, plugins, packages, DLNA, configuration changes, username/password login, subscriptions. A few filters
have no Cove equivalent (frame-rate and bit-rate buckets, interactive, phash distance) and answer with an error
instead of a wrong list. `allSceneMarkers` is refused in favour of the paged `findSceneMarkers`.

Scene editing writes only hand-set tags: tags Cove derives from AI results are shown on a scene but never
written back as hand-set.

## All settings

Environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `COVE_URL` | `http://cove:5073` | Cove's address |
| `COVE_TV_PAT` | none | Cove API token; never sent to clients |
| `COVE_TV_KEY` | none | key clients must present; without it every request is refused |
| `BRIDGE_CONFIG` | `/config/config.yml` | optional YAML settings file |
| `BRIDGE_CACHE` | `/cache` | picture cache and marker index |
| `BRIDGE_CACHE_MAX_MB` | `4096` | size limit of the picture cache |
| `BRIDGE_MEDIA` | `/data` | the library, read-only, at the same path Cove uses (for marker pictures) |
| `BRIDGE_FRAMES` | `1` | `0`: never cut marker pictures with ffmpeg |
| `BRIDGE_MARKER_INDEX` | `1` | `0`: no library-wide marker index |
| `BRIDGE_INDEX_DELAY` | `0.35` | pause in seconds between videos while the index is built |
| `BRIDGE_RULES` | `/rules` | optional folder with per-tag marker rules (CSV; see `app/markers.py`) |
| `BRIDGE_RECORD` | off | file to record each operation name and its variables in (never the key) |
| `LOG_LEVEL`, `HTTPX_LOG_LEVEL` | `INFO`, `WARNING` | logging |

`config.yml` keys and their defaults are in `app/config.py` (`DEFAULTS`): `front_page`, `menu_items`,
`track_activity`, `edit_metadata`, `minimum_play_percent`, `always_start_from_beginning`, `rating_system`,
`default_filters`, `show_dynamic_groups`, `visual_search_prefix`, `visual_search_fallback`, `allow_jobs`, `cors_origins`.

Health endpoints: `/livez` answers 200 whenever the bridge runs (use it for container health checks);
`/healthz` answers 200 only while Cove is reachable, and with the key adds Cove's version, whether that version
was tested, and marker index counts.

## Other tools

- **Whisparr** (Connect → Stash): its connection test is `systemStatus`; after an import it sends `metadataScan`
  with the file's path, optionally followed in the same request by `metadataIdentify`; after a delete it sends
  `metadataClean`. These map to Cove's `POST /api/metadata/scan`, `/identify` and `/clean` and need
  `allow_jobs: true`. Cove identifies videos, not paths, so an identify with paths waits for the running scan to
  finish and then identifies what is under those paths. A clean without paths is always refused.
- **stasharr** (a browser add-on on StashDB pages): asks `findScenes(scene_filter: {stash_id_endpoint: ...})`.
  That maps to Cove's remote-id filter. Because it runs in a browser on another site, its origin must be listed
  in `cors_origins`.
- `jobQueue` and `findJob` answer from Cove's job list.

## Security model

- Every request except the two health endpoints needs the key (`ApiKey` header, or `?apikey=` on media
  addresses for players that send no headers). The key is masked in the bridge's own access log; a reverse proxy
  in front will log it unless told otherwise.
- The Cove token stays on the server. Clients can do exactly what that token allows.
- There are limits on list sizes but no query cost limit: a key holder is trusted like a household member.
- Unexpected errors return a generic message; details go to the log only.

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest -q tests/test_bridge.py        # offline: Cove is faked
docker build -t cove-stash-bridge:dev --build-arg VERSION=dev .   # the build runs the same tests
```

The offline tests run the TV app's own operation documents (`tests/operations/`, copied from
StashAppAndroidTV 0.9.1) against the bridge with a faked Cove.

Against a running bridge (read-only; needs `COVE_TV_KEY` in the environment or in `.env`):

```bash
python3 tests/smoke.py http://bridge-host:9997           # operations, media, marker pictures, guards
python3 tests/compare_stash.py http://bridge-host:9997 http://stash-host:9999   # differences from a real Stash
```

## After a Cove update

Cove's REST API has no version promise. The bridge was built against the version in `app/config.py`
(`TESTED_COVE`), and `/healthz` says whether Cove is on it.

```bash
# needs COVE_TV_PAT and COVE_TV_KEY in the environment, or in the .env file of the current folder
COVE_URL=http://cove-host:5073 BRIDGE_URL=http://bridge-host:9997 python3 tests/cove_upgrade_check.py
```

This reads Cove's API description, compares it with the one saved from the tested version
(`tests/cove-api-baseline.json`) for exactly the operations the bridge calls, then runs the smoke test. Exit
code 1 means something the bridge uses changed. Which operations count as "used" is taken from the bridge's own
source. When the bridge is confirmed on a new version: set `TESTED_COVE`, run it with `--write-baseline`.

## Releases

Pushing a tag `vX.Y.Z` makes the `image` workflow build for x86-64 and ARM64 and publish
`ghcr.io/rabidfurball/cove-stash-bridge:X.Y.Z` and `:latest`.
