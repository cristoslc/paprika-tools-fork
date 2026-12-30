"""In-memory, hash-aware recipe index for search and summary listing.

Paprika's sync API lists recipes as ``{uid, hash}`` stubs only; every
searchable field (name, categories, ingredients, source, timing) requires
one ``GET /v2/sync/recipe/{uid}/`` per recipe. The hosted API also throttles
sustained traffic. Measured 2026-12-13 on the household account:

* the first ~10 requests after idle are fast (about 85 ms each);
* 50 unpaced sequential fetches took 124 s wall, with 4 read timeouts at
  the client's 30 s default;
* 8-way and 16-way concurrency were worse (121 s and 90 s for 64 fetches,
  with 31 and 34 timeouts respectively) — concurrency does not buy
  throughput against this limiter, it only converts stalls into timeouts.

So the index is warmed ONCE per process by a daemon thread, sequentially,
with a short per-request timeout, a start-to-start interval that stays
under the sustained rate, and a backoff on failure. Search and summary
calls never wait for the warm-up: they read the current snapshot and
report ``indexed`` / ``pending`` / ``complete`` so a partial answer is
explicit and is never mistaken for a complete one.

The index also keeps a snapshot file on a named Docker volume (ruling
2026-12-13: a half-hour half-blind window after every recreate is not
usable). At start the saved summaries are loaded and searched at once; the
background thread then compares every uid/hash stub with what is saved and
fetches only what is new or changed, and the file is rewritten whenever
that changes the index. The file is optional by design: absent, damaged
or unwritable means a cold start, which is what happened before the
snapshot existed. The file states its format, its recipe count and
whether it holds a complete index. A file whose format is unknown, whose
count does not match its records or whose records are not index
summaries is ignored whole. An incomplete file is loaded as a head
start and always reported as not complete, and a cold warm-up saves
its progress every 25 recipes. The state is reported in every search
result (``snapshot``, ``index_source``, ``refreshed_at``,
``snapshot_recipes``). The file is written atomically with mode 600 and
holds only the index's own summary fields.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:  # pragma: no cover - typing only; keeps the module stdlib-only
    from .client import PaprikaClient

# Public summary shape (no ingredient text; that stays internal for search).
SUMMARY_FIELDS = (
    "uid",
    "name",
    "categories",
    "rating",
    "difficulty",
    "prep_time",
    "cook_time",
    "total_time",
    "servings",
    "source",
    "source_url",
    "on_favorites",
    "in_trash",
    "created",
)
PUBLIC_SUMMARY_FIELDS = SUMMARY_FIELDS + ("hash",)

STUB_TTL_SECONDS = 60.0
STUB_LIST_TIMEOUT_SECONDS = 10.0
FETCH_INTERVAL_SECONDS = 1.5
FETCH_TIMEOUT_SECONDS = 8.0
STALL_BACKOFF_SECONDS = 15.0
MAX_ATTEMPTS = 3
FAILED_RETRY_SECONDS = 900.0
MAX_RESULTS = 50
MAX_SUMMARY_LIMIT = 200
INGREDIENT_PREVIEW = 5

# --- the saved snapshot between process starts ---

# Where the workload sees its named Docker volume (the CANON `volume` in the
# deploy's reconcile script mounts it there). Nothing mounted, or not
# writable: the index warms from Paprika as before.
SNAPSHOT_DIR = Path("/var/lib/paprika-mcp")
SNAPSHOT_FILENAME = "recipe-index.json"
SNAPSHOT_FORMAT = 1
SNAPSHOT_MAX_BYTES = 64 * 1024 * 1024
# Recipes fetched between progress saves during a cold warm-up, so a restart
# part-way resumes from the recipes already fetched instead of starting over.
CHECKPOINT_EVERY = 25

logger = logging.getLogger(__name__)


class _UtcFormatter(logging.Formatter):
    """One line in the container log, stamped in UTC."""

    converter = time.gmtime


def _configure_log() -> None:
    """Give this module's logger one handler on stderr.

    Nothing in the image configures logging, so Python's default drops every
    INFO record, and a line that is never printed cannot tell an operator
    whether a start was cold or loaded a saved index. The handler belongs to
    this logger alone; the settings of every other logger stay as they are.
    """
    if logger.handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.INFO)
    handler.setFormatter(
        _UtcFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%SZ")
    )
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


_configure_log()


def _clean(value: object) -> object:
    """Turn empty strings into None; never invent a value."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


def resolve_category_names(
    raw_categories: object, category_names_by_uid: dict[str, str]
) -> list[str]:
    """Resolve recipe category references to names.

    Paprika 4 recipe objects carry category UIDs (measured live 2026-12-13),
    while older records and the public API docs describe category NAMES. Both
    shapes are accepted: a value that matches a known UID becomes its name;
    anything else is kept as-is. Order is preserved and duplicates removed.
    """
    names: list[str] = []
    if not isinstance(raw_categories, (list, tuple)):
        return names
    for value in raw_categories:
        text = str(value)
        resolved = category_names_by_uid.get(text)
        if resolved is None:
            resolved = category_names_by_uid.get(text.lower())
        name = resolved if resolved is not None else text
        if name and name not in names:
            names.append(name)
    return names


def summarize_recipe(
    recipe: dict,
    stub_hash: str | None,
    category_names_by_uid: dict[str, str] | None = None,
) -> dict:
    """Build the internal summary used by search and listing.

    ``_ingredients`` and ``_search_text`` are internal (underscore-prefixed)
    and are stripped by ``public_summary``. ``hash`` comes from the sync stub
    because that is the change detector; it is not a stable id.
    """
    category_names_by_uid = category_names_by_uid or {}
    summary = {key: recipe.get(key) for key in SUMMARY_FIELDS}
    summary["uid"] = str(recipe.get("uid") or "")
    summary["categories"] = resolve_category_names(
        recipe.get("categories"), category_names_by_uid
    )
    summary["hash"] = stub_hash if stub_hash is not None else recipe.get("hash")
    ingredients = str(recipe.get("ingredients") or "")
    summary["_ingredients"] = ingredients
    summary["_search_text"] = _search_text(
        summary["name"], summary["categories"], summary["source"], ingredients
    )
    return summary


def public_summary(summary: dict) -> dict:
    """The list-facing summary: no internal search text, no ingredient body."""
    return {key: summary.get(key) for key in PUBLIC_SUMMARY_FIELDS}


def recipe_card(summary: dict, ingredient_preview: int = INGREDIENT_PREVIEW) -> dict:
    """Compact, actionable search result. No directions, no fabricated data."""
    ingredients = [
        line.strip()
        for line in str(summary.get("_ingredients") or "").splitlines()
        if line.strip()
    ]
    rating = summary.get("rating")
    return {
        "uid": summary.get("uid"),
        "name": _clean(summary.get("name")),
        "categories": list(summary.get("categories") or []),
        "rating": rating if isinstance(rating, (int, float)) and rating > 0 else None,
        "total_time": _clean(summary.get("total_time")),
        "servings": _clean(summary.get("servings")),
        "difficulty": _clean(summary.get("difficulty")),
        "ingredients": ingredients[:ingredient_preview],
        "ingredient_count": len(ingredients),
        "source": _clean(summary.get("source")),
    }


def recipe_brief(summary: dict) -> dict:
    """A linked recipe's summary and full ingredient lines from the index.

    Unlike ``recipe_card`` (which previews the first five ingredient lines),
    this keeps every ingredient line so the plan brief can account for each
    one against the pantry. Directions, notes and photos are not in the index.
    """
    ingredients = [
        line.strip()
        for line in str(summary.get("_ingredients") or "").splitlines()
        if line.strip()
    ]
    rating = summary.get("rating")
    return {
        "uid": summary.get("uid"),
        "name": _clean(summary.get("name")),
        "categories": list(summary.get("categories") or []),
        "rating": rating if isinstance(rating, (int, float)) and rating > 0 else None,
        "total_time": _clean(summary.get("total_time")),
        "servings": _clean(summary.get("servings")),
        "difficulty": _clean(summary.get("difficulty")),
        "source": _clean(summary.get("source")),
        "hash": summary.get("hash"),
        "in_trash": bool(summary.get("in_trash")),
        "ingredients": ingredients,
        "ingredient_count": len(ingredients),
    }


def _matches(
    summary: dict,
    terms: list[str],
    category: str | None,
    include_trash: bool,
) -> bool:
    if not include_trash and summary.get("in_trash"):
        return False
    if category is not None:
        wanted = category.strip().casefold()
        names = {str(name).casefold() for name in summary.get("categories") or []}
        if wanted not in names:
            return False
    if terms:
        text = str(summary.get("_search_text") or "")
        if not all(term in text for term in terms):
            return False
    return True


def search_recipe_summaries(
    summaries: list[dict],
    query: str | None = None,
    category: str | None = None,
    max_results: int = 10,
    include_trash: bool = False,
) -> tuple[list[dict], int]:
    """Filter summaries and return ``(cards, total_matches)``.

    Every whitespace-separated query term must appear in the combined
    name/category/ingredient/source text (case-insensitive AND). A search
    with no match returns an empty list — it never falls back to an
    unfiltered dump. At least one of ``query`` / ``category`` is required.
    """
    query_text = (query or "").strip()
    category_text = (category or "").strip()
    if not query_text and not category_text:
        raise ValueError("provide query and/or category; use list_recipes_summary to browse")
    if not 1 <= max_results <= MAX_RESULTS:
        raise ValueError(f"max_results must be between 1 and {MAX_RESULTS}")

    terms = query_text.casefold().split()
    matches = [
        summary
        for summary in summaries
        if _matches(summary, terms, category_text or None, include_trash)
    ]
    needle = query_text.casefold()

    def rank(summary: dict) -> tuple:
        name = str(summary.get("name") or "").casefold()
        rating = summary.get("rating")
        rating = rating if isinstance(rating, (int, float)) else 0
        return (
            0 if needle and name.startswith(needle) else 1,
            0 if needle and needle in name else 1,
            -rating,
            name,
            str(summary.get("uid") or ""),
        )

    matches.sort(key=rank)
    return [recipe_card(summary) for summary in matches[:max_results]], len(matches)


def list_recipe_summaries(
    summaries: list[dict],
    category: str | None = None,
    limit: int = 50,
    offset: int = 0,
    include_trash: bool = False,
) -> tuple[list[dict], int]:
    """Sorted, paginated public summaries plus the total match count."""
    if not 1 <= limit <= MAX_SUMMARY_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_SUMMARY_LIMIT}")
    if offset < 0:
        raise ValueError("offset must be non-negative")
    category_text = (category or "").strip() or None
    matches = [
        summary
        for summary in summaries
        if _matches(summary, [], category_text, include_trash)
    ]
    matches.sort(key=lambda s: (str(s.get("name") or "").casefold(), str(s.get("uid") or "")))
    return [public_summary(summary) for summary in matches[offset:offset + limit]], len(matches)


class SnapshotError(ValueError):
    """The snapshot file exists but cannot be trusted (damaged, unreadable,
    an unknown format or a record that is not an index summary). Nothing
    from the file is used; the index warms from Paprika instead."""


def snapshot_path(directory: Path = SNAPSHOT_DIR) -> Path | None:
    """The snapshot file inside ``directory``, or None when nothing is
    mounted there (then the index stays memory-only)."""
    return directory / SNAPSHOT_FILENAME if directory.is_dir() else None


def _search_text(name: object, categories: list[str], source: object,
                 ingredients: str) -> str:
    return "\n".join(
        (str(name or ""), " ".join(categories), str(source or ""), ingredients)
    ).casefold()


def _restore_summary(uid: str, record: object) -> dict:
    """Rebuild one index summary from its saved record.

    Strict on purpose: a record that is not exactly a summary (unknown or
    missing fields, wrong types, a uid that disagrees with its key) makes the
    whole file untrusted rather than half-serving it.
    """
    allowed = set(SUMMARY_FIELDS) | {"hash", "_ingredients"}
    if not isinstance(record, dict):
        raise SnapshotError(f"record {uid} is not an object")
    if set(record) != allowed:
        raise SnapshotError(f"record {uid} does not carry exactly the index fields")
    for key in SUMMARY_FIELDS:
        value = record[key]
        if key == "categories":
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                raise SnapshotError(f"record {uid}: categories is not a list of names")
        elif not isinstance(value, (str, int, float)) and value is not None:
            raise SnapshotError(f"record {uid}: {key} is not a scalar")
    if record["uid"] != uid:
        raise SnapshotError(f"record {uid}: its uid field disagrees with the key")
    if record["hash"] is not None and not isinstance(record["hash"], str):
        raise SnapshotError(f"record {uid}: hash is not a string")
    if not isinstance(record["_ingredients"], str):
        raise SnapshotError(f"record {uid}: ingredients is not text")
    summary = {key: record[key] for key in SUMMARY_FIELDS}
    summary["hash"] = record["hash"]
    summary["_ingredients"] = record["_ingredients"]
    summary["_search_text"] = _search_text(
        summary["name"], summary["categories"], summary["source"],
        summary["_ingredients"],
    )
    return summary


def read_snapshot(path: Path) -> dict | None:
    """The saved index: ``recipes`` (uid to summary), ``complete`` and
    ``verified_at`` (epoch seconds, or None). None when there is no file.

    Raises SnapshotError when a file is there but cannot be trusted.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SnapshotError(f"cannot read {path.name}: {type(exc).__name__}") from exc
    if len(raw) > SNAPSHOT_MAX_BYTES:
        raise SnapshotError("file is larger than any recipe index can be")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise SnapshotError(f"not valid JSON ({type(exc).__name__})") from exc
    if not isinstance(payload, dict):
        raise SnapshotError("the top level is not an object")
    if payload.get("format") != SNAPSHOT_FORMAT:
        raise SnapshotError(f"unknown format {payload.get('format')!r}")
    count = payload.get("count")
    complete = payload.get("complete")
    verified_at = payload.get("verified_at")
    records = payload.get("recipes")
    if not isinstance(records, dict):
        raise SnapshotError("missing the recipes object")
    if isinstance(count, bool) or not isinstance(count, int) or count != len(records):
        raise SnapshotError("the stated recipe count does not match its records")
    if not isinstance(complete, bool):
        raise SnapshotError("missing the complete flag")
    if verified_at is not None and (
        isinstance(verified_at, bool) or not isinstance(verified_at, (int, float))
    ):
        raise SnapshotError("verified_at is not a time")
    recipes = {}
    for uid, record in records.items():
        if not isinstance(uid, str) or not uid:
            raise SnapshotError("a recipe key is not a uid")
        recipes[uid] = _restore_summary(uid, record)
    return {"recipes": recipes, "complete": complete, "verified_at": verified_at}


def snapshot_payload(recipes: dict[str, dict], *, complete: bool,
                      verified_at: float | None) -> dict:
    """What the snapshot file holds: the index's own summary fields plus the
    change hash, with the recipe count stated beside the records. The
    derived search text is left out and rebuilt on load."""
    return {
        "format": SNAPSHOT_FORMAT,
        "complete": bool(complete),
        "count": len(recipes),
        "verified_at": verified_at,
        "recipes": {
            uid: {key: value for key, value in summary.items()
                  if key != "_search_text"}
            for uid, summary in recipes.items()
        },
    }


def write_snapshot(path: Path, payload: dict) -> None:
    """Replace the snapshot file atomically, readable by its owner only.

    The new bytes go to a temporary name first and then take the real name in
    one step, so a crash can leave the file missing or whole, never torn.
    """
    data = json.dumps(payload, separators=(",", ":")).encode()
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None  # the handle owns the descriptor from here on
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if fd is not None:
            os.close(fd)
    os.replace(temporary, path)


class RecipeIndex:
    """Background-refreshed recipe index with an optional saved snapshot.

    ``client_factory`` is injected so tests can supply a fake client. The
    index never blocks a search on the warm-up; it reports coverage instead.
    ``snapshot_path`` is where the index is saved between process starts;
    None keeps the index memory-only.
    """

    def __init__(
        self,
        client_factory: Callable[[], "PaprikaClient"],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
        snapshot_path: Path | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._snapshot_path = snapshot_path
        self._lock = threading.RLock()
        self._save_lock = threading.Lock()
        self._client: PaprikaClient | None = None
        self._recipes: dict[str, dict] = {}
        self._stub_hashes: dict[str, str | None] = {}
        self._category_names_by_uid: dict[str, str] = {}
        self._queue: deque[str] = deque()
        self._attempts: dict[str, int] = {}
        self._failed: dict[str, float] = {}
        self._in_flight: str | None = None
        self._worker: threading.Thread | None = None
        self._started = False
        self._refreshing = False
        self._stubs_checked_at: float | None = None
        self._last_error: str | None = None
        # Snapshot bookkeeping. `_version` counts content changes; the file
        # is rewritten only when it differs from `_saved_version`.
        self._snapshot_seen = False
        self._snapshot_state = "disabled" if snapshot_path is None else "absent"
        self._snapshot_loaded = False
        self._snapshot_recipes = 0
        self._verified_at: float | None = None
        self._version = 0
        self._saved_version = 0
        self._fetched_since_save = 0

    # --- lifecycle ---

    def start(self) -> None:
        """Load any saved snapshot, then start the background refresh
        (idempotent)."""
        with self._lock:
            self._load_snapshot_locked()
            self._ensure_worker_locked()

    def _load_snapshot_locked(self) -> None:
        """Once per process: adopt the saved index, or note why not."""
        if self._snapshot_seen:
            return
        self._snapshot_seen = True
        if self._snapshot_path is None:
            logger.info(
                "recipe index keeps its index in memory only: %s is not a mounted directory",
                SNAPSHOT_DIR,
            )
            return
        try:
            saved = read_snapshot(self._snapshot_path)
        except SnapshotError as exc:
            self._snapshot_state = "corrupt"
            logger.warning(
                "recipe index snapshot %s was ignored (%s); warming from Paprika",
                self._snapshot_path.name, exc,
            )
            return
        if saved is None:
            self._snapshot_state = "absent"
            logger.info("recipe index cold start: no saved index file; warming from Paprika")
            return
        self._recipes = saved["recipes"]
        self._snapshot_loaded = saved["complete"]
        self._snapshot_recipes = len(self._recipes)
        self._verified_at = saved["verified_at"]
        self._snapshot_state = "loaded" if saved["complete"] else "partial"
        # Counting the load as a change makes the first comparison with
        # Paprika rewrite the file once, so the saved check time follows the
        # restart even when no recipe changed.
        self._version += 1
        logger.info(
            "recipe index snapshot loaded: %d recipes, last checked at %s",
            len(self._recipes), self._verified_at,
        )

    def _save_snapshot(self) -> None:
        """Write the snapshot when the index changed since the last save.

        A cold warm-up is saved as it goes and marked not complete, so a
        later start can use it as a head start without mistaking it for a
        whole index. Never raises into a search: a save that fails is
        recorded in the status and logged once.
        """
        path = self._snapshot_path
        if path is None:
            return
        with self._save_lock:
            with self._lock:
                version = self._version
                if version == self._saved_version:
                    return
                payload = snapshot_payload(
                    self._recipes,
                    complete=(
                        self._stubs_checked_at is not None
                        and not self._queue
                        and self._in_flight is None
                        and not self._failed
                    ),
                    verified_at=self._verified_at,
                )
                self._fetched_since_save = 0
            try:
                write_snapshot(path, payload)
            except OSError as exc:
                with self._lock:
                    first_failure = self._snapshot_state != "unwritable"
                    self._snapshot_state = "unwritable"
                if first_failure:
                    logger.warning(
                        "recipe index snapshot %s could not be written (%s: %s); "
                        "the index stays in memory and a restart warms again",
                        path.name, type(exc).__name__, exc,
                    )
                return
            if payload["complete"]:
                logger.info(
                    "recipe index snapshot written: %d recipes (complete index)", payload["count"]
                )
            with self._lock:
                self._saved_version = version
                self._snapshot_state = "saved"

    def _ensure_worker_locked(self) -> None:
        """Start a worker if work is queued and none is alive.

        Called with ``_lock`` held. The initial warm-up is started by
        ``start()``; later hash changes are queued by a stub refresh, which
        must also be able to restart the worker after it went idle.
        """
        if self._worker is not None and self._worker.is_alive():
            return
        if not self._queue and self._stubs_checked_at is not None:
            return
        self._started = True
        worker = threading.Thread(
            target=self._run, name="paprika-recipe-index", daemon=True
        )
        self._worker = worker
        worker.start()

    def _get_client(self) -> "PaprikaClient":
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    def _category_snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._category_names_by_uid)

    # --- stub sync ---

    def _refresh_stubs(self, force: bool = False) -> bool:
        """Sync uid/hash stubs and category names. Returns success.

        One cheap list call per TTL; never raises into a search. On failure
        the previous snapshot stays readable and the error is reported in
        the status note. When the comparison leaves nothing to fetch, the
        snapshot is saved right away, so a removal or the start-up rewrite
        reaches the file without waiting for a fetch.
        """
        now = self._clock()
        with self._lock:
            if self._refreshing:
                return True
            if (
                not force
                and self._stubs_checked_at is not None
                and now - self._stubs_checked_at < STUB_TTL_SECONDS
            ):
                return True
            self._refreshing = True
        try:
            client = self._get_client()
            stubs = client.list_recipes(timeout=STUB_LIST_TIMEOUT_SECONDS)
            categories = client.list_categories(timeout=STUB_LIST_TIMEOUT_SECONDS)
        except Exception as exc:
            with self._lock:
                self._refreshing = False
                self._last_error = f"stub refresh failed: {type(exc).__name__}"
            return False

        stub_hashes: dict[str, str | None] = {}
        for row in stubs:
            uid = str(row.get("uid") or "")
            if uid:
                stub_hashes[uid] = row.get("hash")
        category_names: dict[str, str] = {}
        for row in categories:
            uid = str(row.get("uid") or "")
            name = row.get("name")
            if uid and name:
                category_names[uid] = str(name)
                category_names[uid.lower()] = str(name)

        now = self._clock()
        with self._lock:
            self._category_names_by_uid = category_names
            vanished = [uid for uid in self._recipes if uid not in stub_hashes]
            for uid in vanished:
                del self._recipes[uid]
            if vanished:
                self._version += 1
            self._stub_hashes = stub_hashes
            queued = set(self._queue)
            if self._in_flight:
                queued.add(self._in_flight)
            for uid, stub_hash in stub_hashes.items():
                cached = self._recipes.get(uid)
                if cached is not None and cached.get("hash") == stub_hash:
                    continue
                if uid in queued:
                    continue
                failed_at = self._failed.get(uid)
                if failed_at is not None and now - failed_at < FAILED_RETRY_SECONDS:
                    continue
                if self._attempts.get(uid, 0) >= MAX_ATTEMPTS and failed_at is None:
                    continue
                self._queue.append(uid)
            self._stubs_checked_at = now
            self._verified_at = self._wall_clock()
            self._refreshing = False
            if self._queue:
                self._ensure_worker_locked()
                return True
        self._save_snapshot()
        return True

    # --- warm worker ---

    def _run(self) -> None:
        try:
            client = self._get_client()
        except Exception as exc:
            with self._lock:
                self._last_error = f"index warm-up could not start: {type(exc).__name__}: {exc}"
                self._started = False
                self._worker = None
            return
        if not self._refresh_stubs(force=True):
            with self._lock:
                # Retry on the next tool call rather than spinning here.
                self._started = False
                self._worker = None
            return

        while True:
            with self._lock:
                if not self._queue:
                    self._worker = None
                    break
                uid = self._queue.popleft()
                self._in_flight = uid
                stub_hash = self._stub_hashes.get(uid)
            started = self._clock()
            try:
                recipe = client.get_recipe(uid, timeout=FETCH_TIMEOUT_SECONDS)
                summary = summarize_recipe(
                    recipe, stub_hash, self._category_snapshot()
                )
            except Exception as exc:
                with self._lock:
                    self._in_flight = None
                    attempts = self._attempts.get(uid, 0) + 1
                    self._attempts[uid] = attempts
                    if attempts < MAX_ATTEMPTS:
                        self._queue.append(uid)
                    else:
                        self._failed[uid] = self._clock()
                    self._last_error = f"{uid}: {type(exc).__name__}"
                self._sleep(STALL_BACKOFF_SECONDS)
                continue
            with self._lock:
                self._in_flight = None
                self._attempts.pop(uid, None)
                self._failed.pop(uid, None)
                if uid in self._stub_hashes:
                    self._recipes[uid] = summary
                    self._version += 1
                self._last_error = None
                self._fetched_since_save += 1
                checkpoint = self._fetched_since_save >= CHECKPOINT_EVERY
            if checkpoint:
                # A cold warm-up saves its progress, so a restart part-way
                # resumes from the recipes already fetched.
                self._save_snapshot()
            elapsed = self._clock() - started
            self._sleep(max(0.0, FETCH_INTERVAL_SECONDS - elapsed))

        # Nothing left to fetch: save whatever was verified, complete or not.
        self._save_snapshot()

    def invalidate(self, uid: str) -> None:
        """Drop one recipe's cached summary and re-check it in the background.

        Called after any recipe write (create, update, trash, restore) so
        search_recipes and list_recipes_summary never serve a stale version:
        the expired summary is removed immediately, so an edited or trashed
        recipe cannot be returned from the old cache, and the stub check is
        marked stale so the background worker compares hashes with Paprika and
        refetches the recipe. The saved snapshot is rewritten at once without
        the expired summary (marked not complete) so a restart cannot resurrect
        it, and the completed refetch writes the fresh index. A write that
        touches an unknown uid still forces a stub re-check and is harmless.
        """
        uid_text = str(uid or "").strip()
        if not uid_text:
            return
        with self._lock:
            self._recipes.pop(uid_text, None)
            self._stub_hashes.pop(uid_text, None)
            self._failed.pop(uid_text, None)
            self._attempts.pop(uid_text, None)
            try:
                self._queue.remove(uid_text)
            except ValueError:
                pass
            # An in-flight fetch of this uid must not write its old result:
            # removing the uid from _stub_hashes makes the worker skip it.
            self._stubs_checked_at = None
            self._snapshot_loaded = False
            self._version += 1
            self._ensure_worker_locked()
        self._save_snapshot()

    # --- read side ---

    def _status_locked(self) -> dict:
        pending = len(self._queue) + (1 if self._in_flight else 0)
        failed = len(self._failed)
        checked = self._stubs_checked_at is not None
        # Warming means fetch work is queued or in flight. A cold start has
        # listed no work until its first stub refresh returns; an index
        # adopted from a complete snapshot has nothing to wait for.
        warming = self._worker is not None and (
            pending > 0 or (not checked and not self._snapshot_loaded)
        )
        complete = (
            (checked or self._snapshot_loaded)
            and pending == 0
            and failed == 0
            and not warming
        )
        return {
            "indexed": len(self._recipes),
            "pending": pending,
            "failed": failed,
            "complete": complete,
            "warming": warming,
            "last_error": self._last_error,
            "index_source": "live" if checked else "snapshot",
            "refreshed_at": self._verified_at,
            "snapshot_recipes": self._snapshot_recipes,
            "snapshot": self._snapshot_state,
        }

    @staticmethod
    def _note(status: dict) -> str | None:
        if status["complete"]:
            if status["index_source"] == "snapshot" and status["last_error"]:
                return (
                    "the saved recipe index could not be re-checked "
                    f"(last error: {status['last_error']}); it was last "
                    f"checked at {status['refreshed_at']} (epoch seconds) and "
                    "may be out of date"
                )
            return None
        parts: list[str] = []
        if status["pending"] == 0 and status["failed"]:
            parts.append(
                f"the recipe index finished with {status['failed']} recipes "
                "that could not be fetched"
            )
        elif status["indexed"] == 0:
            parts.append("the recipe index is still starting")
        else:
            parts.append(
                f"the recipe index is still building "
                f"({status['indexed']} indexed, {status['pending']} pending)"
            )
        if status["last_error"]:
            parts.append(f"last error: {status['last_error']}")
        parts.append("results may be incomplete; try again shortly")
        return "; ".join(parts)

    def _snapshot(self) -> tuple[list[dict], dict]:
        self.start()
        refreshed = self._refresh_stubs(force=False)
        with self._lock:
            if self._stubs_checked_at is None and not self._recipes:
                detail = self._last_error or "the recipe index is still starting"
                raise RuntimeError(f"Paprika recipe index is unavailable: {detail}")
            status = self._status_locked()
            if not refreshed and status["last_error"] is None:
                status["last_error"] = "stub refresh failed"
            return list(self._recipes.values()), status

    def _freshness(self, status: dict) -> dict:
        """The coverage and freshness block carried by index read results."""
        return {
            "indexed": status["indexed"],
            "pending": status["pending"],
            "failed": status["failed"],
            "complete": status["complete"],
            "note": self._note(status),
            "index_source": status["index_source"],
            "refreshed_at": status["refreshed_at"],
            "snapshot_recipes": status["snapshot_recipes"],
            "snapshot": status["snapshot"],
        }

    def _unavailable_freshness(self) -> dict:
        with self._lock:
            status = self._status_locked()
            if status["last_error"] is None:
                status["last_error"] = "the recipe index is still starting"
            return self._freshness(status)

    def plan_recipes(self, uids: list[str]) -> dict:
        """Linked recipe briefs from the index plus the index freshness state.

        Read-only and never fetches a recipe body: a uid the index does not
        hold maps to None (the caller reports it as not indexed beside the
        index note). When the index is unavailable (still starting with no
        saved entries), every uid maps to None and the freshness carries the
        note instead of raising.
        """
        unique = list(
            dict.fromkeys(str(u).strip() for u in uids if str(u or "").strip())
        )
        try:
            summaries, status = self._snapshot()
        except RuntimeError:
            return {
                "recipes": {uid: None for uid in unique},
                "index": self._unavailable_freshness(),
            }
        by_uid = {str(s.get("uid")): s for s in summaries}
        return {
            "recipes": {
                uid: (recipe_brief(by_uid[uid]) if uid in by_uid else None)
                for uid in unique
            },
            "index": self._freshness(status),
        }

    def search(
        self,
        query: str | None = None,
        category: str | None = None,
        max_results: int = 10,
        include_trash: bool = False,
    ) -> dict:
        summaries, status = self._snapshot()
        cards, total = search_recipe_summaries(
            summaries,
            query=query,
            category=category,
            max_results=max_results,
            include_trash=include_trash,
        )
        return {
            "recipes": cards,
            "count": len(cards),
            "total_matches": total,
            **self._freshness(status),
        }

    def list_summaries(
        self,
        category: str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_trash: bool = False,
    ) -> dict:
        summaries, status = self._snapshot()
        rows, total = list_recipe_summaries(
            summaries,
            category=category,
            limit=limit,
            offset=offset,
            include_trash=include_trash,
        )
        return {
            "recipes": rows,
            "total": total,
            "offset": offset,
            "limit": limit,
            **self._freshness(status),
        }
