# Radarr and Sonarr

Command line tools for the v3 API of Radarr and Sonarr. All of them need Python 3.9+; only `tomatorr.py` needs an extra package (`requests`).

Keys are read from environment variables:

| Variable | Used by |
|---|---|
| `SONARR_API_KEY`, `SONARR_URL` | importarr, sortarr |
| `RADARR_API_KEY`, `RADARR_URL` | all |
| `TMDB_TOKEN` | sortarr |
| `OMDB_API_KEY` | tomatorr, radarr-analytics (optional) |

The URLs default to `http://localhost:8989` and `http://localhost:7878`. For `radarr-analytics.py`, `RADARR_URL` must include `/api/v3`.

Messages are in German.

## importarr.py

Imports finished downloads that Sonarr or Radarr did not pick up. The app scans the folders itself, the script asks about unknown titles, shows a plan and, after your confirmation, imports and checks every file.

- Finds out by itself under which path the container sees the folder.
- Corrects episode numbers that Sonarr converted wrongly, using the episode titles.
- Never scans library folders.
- Remembers scan results and your answers in `sortarr.<app>.json`.

```bash
python3 importarr.py sonarr /mnt/user/usenet/complete/tv --dry-run
```

Without `--dry-run` it imports. `--force` also imports files the app rejected and can replace better ones.

## sortarr.py

Moves titles between a kids and a default root folder, based on the German age rating from TMDB. If there is none, the US rating is converted, marked as an estimate and only applied after a separate question. Titles without a rating are never moved.

```bash
python3 sortarr.py sonarr --kids KIDS --default DEFAULT --max-age 6
```

This only shows the plan. Add `--move` to move after confirmation. TMDB data and your "never" answers are kept in `sortbyage.json`.

## tomatorr.py

Lists movies you may want to delete. Filters can be combined; by default all of them must match.

```bash
python3 tomatorr.py --unwatched --added-older 365 --imdb-below 6
```

- `--unwatched` needs Plex or Jellyfin.
- `--keep-tag` protects movies with a Radarr tag.
- `--csv`, `--json` and `--discord` export the list.
- `--delete` removes the movies **including their files**, after you type a confirmation.

`--init-config` creates `tomatorr.json` as an alternative to environment variables. `--help` lists all options.

## radarr-analytics.py

Prints a report about your library in 15 sections: ratings, rankings, genres, decades, directors, quality, collections, cleanup candidates, duplicates and missing movies. It changes nothing in Radarr.

```bash
export RADARR_API_KEY="..."
export OMDB_API_KEY="..."
python3 radarr-analytics.py
```

Rotten Tomatoes scores come from OMDb and are stored in a snapshot, so each movie is only queried once.

| Option | Effect |
|---|---|
| `--offline` | Uses only scores from the snapshot |
| `--refresh` | Queries all scores again |
| `--top 25` | Longer rankings |

The snapshot is stored in `/boot/config/plugins/radarr_cache.json`; change it with `RADARR_CACHE_FILE`. So far the script has been tested against a simulated Radarr only. The section on directors stays empty if your Radarr version does not deliver them.
