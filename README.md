# cove-stash-bridge

Use apps made for [Stash](https://github.com/stashapp/stash) with a [Cove](https://github.com/yourcove/cove)
media server.

Cove has no TV app of its own yet. This bridge lets you use the Android TV app
[StashAppAndroidTV](https://github.com/damontecres/StashAppAndroidTV) (and other Stash clients) with Cove: you
run the bridge next to Cove, then add it in the app as if it were a Stash server. The app is used as it is;
nothing is installed on the TV beyond the app itself.

Independent project, not affiliated with Cove or Stash. Tested with Cove 1.8.0 and StashAppAndroidTV 0.9.1 on
an Nvidia Shield and a Sony Android TV.

## Read this first: a stopgap, not the way to build for Cove

This bridge exists to get existing Stash apps working with Cove quickly. It is a temporary measure, and Cove's
developer has asked that it be described that way:

- **Cove is not Stash.** The bridge translates between two different systems and there is no guarantee it will
  keep working. A Cove update can break it.
- **Much of what Cove can do has no place in Stash's API**, so none of that is reachable through the bridge.
- **Do not build new tools or extensions for Cove on top of the bridge.** You would be limiting what your tool can
  do and tying it to something more likely to break. Use [Cove's own API](https://github.com/yourcove/cove)
  directly.
- **The long-term answer for each app is to talk to Cove natively.** Using the existing Android TV app through
  the bridge makes sense as a first step; converting that app to Cove's API would be the better next one.

## What you get on the TV

- **Browse** your videos, people, studios, tags, groups, galleries and images, with the app's filters and sorting.
- **Play** with seeking, scrub thumbnails and subtitles. Files the TV cannot play directly are converted by Cove.
- **Pick up where you left off**: resume position, play counts, star ratings and favourites are saved in Cove.
- **Markers**: Cove's AI segments appear as chapter-like markers you can browse across the whole library, each
  with a picture. You can add your own markers from the TV.
- **Cove's extras**: home rows for "Continue watching", Watch History and Cove's recommendations; "more like
  this" on a video's page; Cove's saved filters; and search by description (below).
- **Edit from the couch** (optional): change a video's title, date, studio, people and tags.

## Install

You need:

1. A running Cove server.
2. A Cove API token: in Cove, Settings → API tokens. Which permissions to give it is listed
   [below](#cove-token-permissions).
3. A key of your own choosing (any password-like text). The TV app will ask for it as its "API key".

```bash
mkdir cove-stash-bridge && cd cove-stash-bridge
curl -fsSLO https://raw.githubusercontent.com/rabidfurball/cove-stash-bridge/main/docker-compose.yml
curl -fsSL -o .env https://raw.githubusercontent.com/rabidfurball/cove-stash-bridge/main/.env.example
```

Open `.env` and fill in the three values:

| Setting | What to put |
|---|---|
| `COVE_URL` | Cove's address as the bridge can reach it, for example `http://cove-host:5073` (use the name or address of the machine Cove runs on) |
| `COVE_TV_PAT` | the Cove API token |
| `COVE_TV_KEY` | the key you chose |

Then start it and check it:

```bash
docker compose up -d
curl http://localhost:9997/healthz        # {"status":"ok",...} once it can reach Cove
```

The image is `ghcr.io/rabidfurball/cove-stash-bridge` and runs on ordinary PCs and on ARM machines such as a
Raspberry Pi.

## Connect the TV app

In StashAppAndroidTV: Settings → Manage servers → Add server.

- **URL:** `http://<the bridge's address>:9997`
- **API key:** your `COVE_TV_KEY`

If you already use the app with a real Stash server, that entry stays, and you can switch between the two.

## Cove token permissions

Give the token read access to your library, plus what you want the TV to be able to do:

| To allow | Add these permissions |
|---|---|
| Saving filters from the app | `savedfilters.write` |
| Adding, changing and removing your own markers | `segments.write`, `segments.delete` |
| Editing videos and creating tags, people, studios and groups | `videos.write`, `tags.write`, `performers.write`, `studios.write`, `groups.write` |

Leave out the other delete permissions: the bridge never deletes videos, people, tags, studios or files. Plays
and ratings are saved for the Cove user the token belongs to.

## Search by description

If your Cove has the AI visual extension, the app's search box can find videos by what they show:

- `~a beach at sunset` (start the search with `~`) searches by description.
- A normal search that finds nothing by title or text falls back to it by itself.

Results come best match first.

## Other tools that talk to Stash

The bridge is not only for the TV app. Anything that can use a Stash server can point at it:

- **Whisparr.** In Whisparr, add a Stash connection with the bridge's address and your key. With `allow_jobs`
  switched on (below), Whisparr can then tell Cove to scan a new file, identify it, and clean up after a delete.
- **stasharr** and other browser add-ons that check "do I already have this scene?". List the site they run on
  under `cors_origins`, for example `https://stashdb.org`.
- **Scripts and other Stash clients.** Browsing, searching and lookups by StashDB id work. Administration
  beyond the jobs above does not; see "What it does not do".

Both switches are off unless you turn them on.

## Settings

Everything works without a settings file. To change things, copy
[`config.example.yml`](config.example.yml) to `config/config.yml` next to the compose file and restart. The most
useful switches:

| Setting | Default | Meaning |
|---|---|---|
| `track_activity` | `true` | `false`: the TV leaves no trace in Cove (no resume positions, no plays) |
| `edit_metadata` | `true` | `false`: nothing about a video can be changed from the TV, and nothing created |
| `allow_jobs` | `false` | `true`: tools may start scan, identify, generate and clean jobs in Cove. Needs `library.scan`, `library.identify`, `library.clean` and `jobs.run` on the Cove token |
| `cors_origins` | none | web sites whose pages may call the bridge from a browser |
| `front_page` | built in | the rows on the app's home screen |
| `menu_items` | all | the entries in the app's side menu |

**Home rows from Cove.** Each Cove recommender and each of Cove's dynamic groups can be a home row. They are
named `cove-rec-<name>` (for example `cove-rec-niche`) and `cove-group-<name>` (for example
`cove-group-watch-history`). They all show up in the app's saved-filter list; put the ones you like into
`front_page`.

**Sharper marker pictures.** Cove only has small thumbnails for a point in a video. If you give the bridge
read-only access to your media folder, at the same path Cove sees it, it cuts proper pictures itself. See the
commented line in `docker-compose.yml`.

## Good to know

- **Keep it on your home network.** The bridge speaks plain HTTP. To use it from outside, put it behind a VPN or
  an HTTPS reverse proxy.
- **Treat the key like a password to your library.** Anyone who has it can do whatever the Cove token allows.
- **What it does not do:** delete or merge things, bulk edits, and most of Stash's own administration
  (scrapers, plugins, settings). Use Cove's web page for those. The matching buttons in the app answer
  "not supported".
- **After updating Cove**, check the bridge still works: Cove's API can change between versions. If the TV
  suddenly shows errors after a Cove update, see [Troubleshooting](#troubleshooting) and
  [the developer notes](docs/DEVELOPMENT.md#after-a-cove-update).

## Updating

```bash
docker compose pull && docker compose up -d
```

Restart the app on the TV afterwards so it picks up new menu entries and home rows.

## Troubleshooting

| What you see | What to check |
|---|---|
| The app says it cannot connect | Open `http://<bridge>:9997/healthz` in a browser. No answer: the bridge is not running or the address is wrong. `cove unreachable`: `COVE_URL` or the Cove token is wrong |
| "Unauthorized" in the app | The API key in the app is not the same as `COVE_TV_KEY` |
| Lists load but nothing plays | The TV must be able to reach the bridge's address directly. Check the URL you typed uses an address the TV can reach, not `localhost` |
| Pictures or rows are out of date | Restart the app on the TV; it keeps its own cache |
| Marker pictures are tiny | The media folder is not mounted, or not at the same path as in Cove |
| An action says "not supported" | That operation is not built; see "What it does not do" |

`docker compose logs bridge` shows one line per thing the app asked for, which usually says what went wrong.

## More

- [Developer notes](docs/DEVELOPMENT.md): how it works, every setting, which Stash operations are covered,
  running the tests, checking a new Cove version.
- Found a problem or want something added? Open an issue on this repository.

## License

AGPL-3.0, see [LICENSE](LICENSE). The Stash schema files and the app's operation documents included for testing
come from the Stash and StashAppAndroidTV projects (both AGPL-3.0).
