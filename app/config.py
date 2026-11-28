"""Settings: environment for secrets and addresses, an optional YAML file for what the TV shows."""
import copy
import logging
import os

import yaml

COVE_URL = os.environ.get("COVE_URL", "http://cove:5073").rstrip("/")
# stripped: a trailing newline or space (a quoted .env value, a secret file) would otherwise end up in a header
COVE_PAT = os.environ.get("COVE_TV_PAT", "").strip()
BRIDGE_KEY = os.environ.get("COVE_TV_KEY", "").strip()
CONFIG_PATH = os.environ.get("BRIDGE_CONFIG", "/config/config.yml")

# The app refuses servers older than v0.30.0 and parses this string strictly (vX.Y.Z).
STASH_VERSION = "v0.31.1"
# The Cove version the bridge was built and tested against. Another version still works as far as its REST API
# is unchanged; /healthz says so and tests/cove_upgrade_check.py shows what changed.
TESTED_COVE = "1.8.0"
BRIDGE_VERSION = os.environ.get("BRIDGE_VERSION", "dev")


def _saved(filter_id: str) -> dict:
    return {"__typename": "SavedFilter", "savedFilterId": filter_id}


def _row(message_id: str, objects: str, mode: str, sort: str) -> dict:
    return {
        "__typename": "CustomFilter",
        "message": {"id": message_id, "values": {"objects": objects}},
        "mode": mode,
        "sortBy": sort,
        "direction": "DESC",
    }


DEFAULTS: dict = {
    # Home rows, in the shape of Stash's ui.frontPageContent. Change it in config.yml.
    "front_page": [
        _row("recently_released_objects", "Scenes", "SCENES", "date"),
        # Bridge-made rows (saved_filters.VIRTUAL): where you stopped, and Cove's recommendations.
        # A Cove saved filter can be a row too: {"__typename": "SavedFilter", "savedFilterId": "<its id>"}.
        _saved("cove-continue"),
        _saved("cove-recommended"),
        # More rows the bridge offers (see findSavedFilters for the full list on your Cove):
        #   cove-group-<name>   a Cove dynamic group, e.g. cove-group-watch-history, cove-group-save-for-later
        #   cove-rec-<name>     one Cove recommender, e.g. cove-rec-niche, cove-rec-affinity
        _saved("cove-group-watch-history"),
        _row("recently_added_objects", "Studios", "STUDIOS", "created_at"),
        _row("recently_released_objects", "Groups", "GROUPS", "date"),
        _row("recently_added_objects", "Performers", "PERFORMERS", "created_at"),
        _row("recently_released_objects", "Galleries", "GALLERIES", "date"),
    ],
    # Left-hand menu of the app. Only what the bridge can answer.
    "menu_items": ["scenes", "images", "markers", "performers", "studios", "tags", "groups", "galleries"],
    # true: the app reports resume position and plays, and the bridge writes them to Cove (activity.py).
    # false: the app sends nothing and the TV leaves no trace in Cove.
    "track_activity": True,
    # may clients change a scene's own metadata (title, tags, performers, studio…) and create tags, performers,
    # studios and groups? Needs a Cove token with the matching write permissions. Ratings and favourites are
    # per-user and always allowed.
    "edit_metadata": True,
    # Percent of a video that must play before the app counts a play.
    "minimum_play_percent": 5,
    "always_start_from_beginning": False,
    "rating_system": {"type": "stars", "starPrecision": "full"},
    # Stash ui.defaultFilters (per-page default sort/filter), passed through untouched.
    "default_filters": {},
    # Cove groups of kind "dynamic" (Continue Watching, ...) are hidden by default.
    "show_dynamic_groups": False,
    # May clients start jobs in Cove (scan, clean, identify, generate)? Tools such as Whisparr ask for this through
    # their "Stash" connection. Off by default; needs library.scan / library.clean / library.identify / jobs.run
    # on the Cove token. A clean without paths (the whole library) is always refused.
    "allow_jobs": False,
    # Web pages allowed to call the bridge from a browser (CORS), for add-ons that run on another site, such as
    # stasharr on https://stashdb.org. Empty = none.
    "cors_origins": [],
    # Search by description (needs Cove's AI visual extension). A search starting with this text asks for it
    # outright ("~a beach at sunset"); "" switches that off.
    "visual_search_prefix": "~",
    # A plain search that finds nothing by text is answered by description instead.
    "visual_search_fallback": True,
}


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            user = yaml.safe_load(fh) or {}
        if isinstance(user, dict):
            cfg.update(user)
    except FileNotFoundError:
        pass
    except (OSError, yaml.YAMLError) as e:
        # An unreadable or broken settings file must not keep the TV from connecting.
        logging.getLogger("bridge.config").error("ignoring %s, using built-in defaults: %s", CONFIG_PATH, e)
    return cfg
