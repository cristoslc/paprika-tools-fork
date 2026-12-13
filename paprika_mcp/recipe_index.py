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

The index is memory-only by design. The ToolHive stdio workload has no
persistent volume, so a container recreate re-warms in the background;
the container is long-lived (days), which amortizes the one warm-up.
"""

from __future__ import annotations

import threading
import time
from collections import deque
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
    summary["_search_text"] = "\n".join(
        (
            str(recipe.get("name") or ""),
            " ".join(summary["categories"]),
            str(recipe.get("source") or ""),
            ingredients,
        )
    ).casefold()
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


class RecipeIndex:
    """Background-warmed, memory-only recipe index.

    ``client_factory`` is injected so tests can supply a fake client. The
    index never blocks a search on the warm-up; it reports coverage instead.
    """

    def __init__(
        self,
        client_factory: Callable[[], "PaprikaClient"],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[], None] = time.sleep,
    ) -> None:
        self._client_factory = client_factory
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.RLock()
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

    # --- lifecycle ---

    def start(self) -> None:
        """Start the one-time background warm-up (idempotent)."""
        with self._lock:
            self._ensure_worker_locked()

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
        the status note.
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
            for uid in [uid for uid in self._recipes if uid not in stub_hashes]:
                del self._recipes[uid]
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
            self._refreshing = False
            if self._queue:
                self._ensure_worker_locked()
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
                    return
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
                self._last_error = None
            elapsed = self._clock() - started
            self._sleep(max(0.0, FETCH_INTERVAL_SECONDS - elapsed))

    # --- read side ---

    def _status_locked(self) -> dict:
        pending = len(self._queue) + (1 if self._in_flight else 0)
        failed = len(self._failed)
        warming = self._worker is not None and (
            self._stubs_checked_at is None or pending > 0
        )
        complete = (
            self._stubs_checked_at is not None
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
        }

    @staticmethod
    def _note(status: dict) -> str | None:
        if status["complete"]:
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
            "indexed": status["indexed"],
            "pending": status["pending"],
            "failed": status["failed"],
            "complete": status["complete"],
            "note": self._note(status),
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
            "indexed": status["indexed"],
            "pending": status["pending"],
            "failed": status["failed"],
            "complete": status["complete"],
            "note": self._note(status),
        }