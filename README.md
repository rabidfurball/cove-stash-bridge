# cove-stash-bridge

Use apps written for [Stash](https://github.com/stashapp/stash) with a [Cove](https://github.com/yourcove/cove)
media server.

Cove has a REST API. Many media clients, most usefully the Android TV app
[StashAppAndroidTV](https://github.com/damontecres/StashAppAndroidTV), speak Stash's GraphQL API. This
bridge sits between the two: it answers the Stash GraphQL operations a client sends, translates each one
to Cove's REST API, and passes video, pictures and subtitles through. The client is used unmodified; you
add the bridge as a "Stash server" in its settings.

It is an independent project, not affiliated with Cove or Stash.

## Status

- Built and tested against **Cove 1.8.0** and **StashAppAndroidTV 0.9.1**, on an Nvidia Shield and a Sony
  Android TV. Cove's REST API has no version promise, so check after a Cove update (see below).
- **73 of the 211** root operations in Stash's schema are implemented (42 queries, 31 mutations): everything the TV app needs to browse,
  filter, play and track playback, plus a set other clients and scripts commonly use. The rest answer with a
  clear `not supported by the Cove TV bridge` error.
- Written for a home library of videos and pictures of any kind: family videos, recorded talks, courses,
  concerts.

### What works

| Area | Details |
|---|---|
| Browsing | videos ("scenes"), people ("performers"), studios, tags, groups, galleries, images, with Stash's filters and sorts mapped to Cove's |
| Playback | direct play with seeking, HLS and MP4 transcodes from Cove, scrub thumbnails, subtitles (SRT is converted to WebVTT) |
| Play tracking | resume position, play count, like counter (Stash's `o_counter`), star ratings, favourites; written to Cove for the user the token belongs to |
| Markers | Cove's AI segments merged into chapter-like markers, browsable across the library; markers made by hand can be created, changed and deleted |
| Saved filters | Cove's saved filters appear in the app; filters can be saved from the app |
| Cove-only extras | rows for "Continue watching", Cove's recommendations (one combined, or one per recommender) and Cove's dynamic groups such as Watch History; "more like this" on a video's page (by picture, else by sound); search by description (see below) |
| Editing | a video's title, details, date, studio, people, groups and tags; creating tags, people, studios and groups (can be switched off) |

### Search by description

With Cove's AI visual extension, the search box of a client can find videos by what they show:

- `~a beach at sunset` (a search starting with `~`) asks for it outright;
- a plain search that finds nothing by title or text falls back to it automatically.

Results come best match first; the sort order chosen in the client is ignored for these. Both behaviours can be
changed in `config.yml` (`visual_search_prefix`, `visual_search_fallback`).

### Home rows from Cove

Every Cove recommender and every Cove dynamic group is offered as a saved filter with a name-based id:
`cove-rec-<name>` (for example `cove-rec-niche`) and `cove-group-<name>` (for example `cove-group-watch-history`).
They appear in the client's saved-filter list and can be put on the home screen through `front_page` in
`config.yml`. A row your Cove does not have simply stays empty.

### What does not

- Deleting or merging library items (videos, people, tags, studios, groups, files), bulk updates, file
  operations. The only things a client can delete are markers made by hand, saved filters, and its own plays,
  likes and ratings.
- Stash's own machinery: scrapers, plugins, packages, DLNA, configuration changes, the job queue,
  username/password login. Use Cove's web UI for administration.
- Subscriptions (live job progress).
- A few filters without a Cove equivalent (for example frame rate and bit rate buckets). They return an error
  instead of a wrong list.

## Install

You need a running Cove, a Cove API token (Cove → Settings → API tokens; permissions below) and a key of your
own choosing that clients will send as their "API key".

```bash
mkdir cove-stash-bridge && cd cove-stash-bridge
curl -fsSLO https://raw.githubusercontent.com/rabidfurball/cove-stash-bridge/main/docker-compose.yml
curl -fsSL -o .env https://raw.githubusercontent.com/rabidfurball/cove-stash-bridge/main/.env.example
# edit .env: COVE_URL, COVE_TV_PAT, COVE_TV_KEY
docker compose up -d
curl http://localhost:9997/healthz        # {"status":"ok",...} once Cove answers
```

Then, in the client (for example StashAppAndroidTV: Settings → Manage servers → Add server): URL
`http://<host>:9997`, API key = your `COVE_TV_KEY`. Your existing Stash server entry, if any, stays.

- Images: `ghcr.io/rabidfurball/cove-stash-bridge`, tags `latest` and each version (`0.9.2`), for x86-64 and ARM64.
- Update: `docker compose pull && docker compose up -d`. After updating **Cove**, see "After a Cove update".
- Build it yourself instead: clone this repository and use `build: .` in the compose file.
- The bridge must be able to reach Cove at `COVE_URL`. If Cove runs in Docker on the same host, put both on one
  Docker network and use Cove's service name, or use the host's LAN address.

### Cove token permissions

Read access to the library, plus:

| For | Permissions |
|---|---|
| Saving filters from a client | `savedfilters.write` |
| Hand-made markers | `segments.write`, `segments.delete` |
| Editing and creating (optional) | `videos.write`, `tags.write`, `performers.write`, `studios.write`, `groups.write` |

Apart from `segments.delete` (hand-made markers) give it no delete permissions: the bridge never deletes
library items. Play tracking is recorded for the user who owns the token.

### Settings

Environment:

| Variable | Meaning |
|---|---|
| `COVE_URL` | address of Cove as the bridge reaches it, e.g. `http://cove:5073` |
| `COVE_TV_PAT` | the Cove API token (never sent to clients) |
| `COVE_TV_KEY` | the key clients must present; requests without it are refused |
| `BRIDGE_CONFIG` | optional YAML file, default `/config/config.yml` (see `config.example.yml`) |
| `BRIDGE_CACHE` | folder for cached pictures and the marker index, default `/cache` |
| `BRIDGE_MEDIA` | the library, mounted read-only at the same path Cove uses; only needed for sharper marker pictures |
| `BRIDGE_RULES` | optional folder with per-tag marker rules (see `app/markers.py`) |

Less common: `BRIDGE_CACHE_MAX_MB` (picture cache size, default 4096), `BRIDGE_FRAMES=0` (never cut marker
pictures with ffmpeg), `BRIDGE_MARKER_INDEX=0` (no library-wide marker index), `BRIDGE_RECORD=<file>` (write each
operation name and its variables to a file, for debugging a client; never the key), `LOG_LEVEL`.

`config.yml` sets the home rows, the menu, and two switches:

- `track_activity: false`: clients are told not to report playback, and the bridge writes no resume positions
  or plays even if one does.
- `edit_metadata: false`: clients cannot change a video's metadata or create tags, people, studios and groups.
  Ratings, favourites, saved filters and hand-made markers stay allowed; to block those too, leave the
  matching permission off the Cove token.

Health: `/livez` answers 200 whenever the bridge runs (use it for container health checks). `/healthz` answers
200 only while Cove is reachable; with the key it also reports versions and the marker index.

### Security notes

- The bridge is meant for a home network or a private overlay network. It serves plain HTTP; put it behind a
  TLS reverse proxy if it must cross an untrusted network.
- Every request except `/healthz` needs the key. The Cove token stays on the server.
- Clients get exactly what the Cove token may do, so scope the token to what you want a TV remote to be able
  to change.
- Anyone holding the key is trusted like a household member: there are limits on list sizes, but no query cost
  limit, so a key holder can make the bridge and Cove work hard. Do not hand the key to people you would not
  give the Cove login to.
- The key appears in stream URLs (players that send no headers need it there). The bridge masks it in its own
  access log; a reverse proxy in front will log it unless told otherwise.

## How it works

- `app/stash_schema/` is Stash's GraphQL schema (v0.31.1), unchanged, so types and nullability match what
  clients expect. `app/resolvers.py` implements the operations; `app/mapping.py` and `app/filters.py` translate
  objects and filters; `app/media.py` proxies media under the bridge's own address, because clients send their
  key only to the server they were given.
- Cove verifies its token with bcrypt on every request (about a quarter of a second), so pictures are cached
  on disk and slow lists are cached in memory.
- Markers: Cove stores many short AI segments. The bridge merges neighbouring segments of the same tag into
  markers and keeps a small SQLite index so markers can be listed, filtered and counted across the library.
  It is rebuilt automatically if deleted.

## After a Cove update

```bash
# needs COVE_TV_PAT and COVE_TV_KEY in the environment, or in the .env file of the current folder
COVE_URL=http://cove-host:5073 BRIDGE_URL=http://bridge-host:9997 python3 tests/cove_upgrade_check.py
```

This compares Cove's API description with the one saved from the tested version, for exactly the operations
the bridge calls, then runs a read-only smoke test. Exit code 1 means something the bridge uses changed.

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest -q tests/test_bridge.py     # offline: Cove is faked
```

The tests run the TV app's own operation documents (`tests/operations/`) against the bridge. The image build
runs them too.

## License

AGPL-3.0, see `LICENSE`. The schema files in `app/stash_schema/` and the operation documents in
`tests/operations/` come from the Stash and StashAppAndroidTV projects (both AGPL-3.0) and keep their terms.
