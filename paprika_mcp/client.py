import base64
import gzip
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

import httpx

BASE_URL = "https://www.paprikaapp.com/api"

# Paprika limits requests per account. Measured 2026-12-13 on the household
# account: about ten requests are served quickly, then later ones stall; 50
# unpaced sequential reads took 124 s with four read timeouts, and running
# requests concurrently was slower still. Every request this process sends
# shares one pacer, so the index warm-up and the write tools cannot burst
# against each other or against the household's own app.
MIN_REQUEST_INTERVAL_SECONDS = 1.5
RETRY_BACKOFF_SECONDS = 2.0

_pace_lock = threading.Lock()
_next_request_at = 0.0


def _pace() -> None:
    """Wait until the previous request started long enough ago."""
    global _next_request_at
    with _pace_lock:
        now = time.monotonic()
        wait = _next_request_at - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _next_request_at = now + MIN_REQUEST_INTERVAL_SECONDS


def _send(method: str, url: str, headers: dict, **kwargs):
    """Send one paced request, retried once on a transport timeout.

    The retry repeats the SAME request. Paprika writes are upserts keyed by
    the record uid, so repeating a write whose response was lost cannot
    create a duplicate record.
    """
    for attempt in (1, 2):
        _pace()
        try:
            return httpx.request(method, url, headers=headers, **kwargs)
        except (httpx.TimeoutException, httpx.TransportError):
            if attempt == 2:
                raise
            time.sleep(RETRY_BACKOFF_SECONDS)


class PaprikaClient:
    """HTTP client for the Paprika Recipe Manager API."""

    def __init__(self, email: str, password: str, token_cache_path: Path | None = None) -> None:
        self.email = email
        self.password = password
        self._token: Optional[str] = None
        self._token_cache_path = token_cache_path
        self._load_cached_token()

    def _load_cached_token(self) -> None:
        if not self._token_cache_path:
            return
        try:
            if not self._token_cache_path.exists():
                return
            data = json.loads(self._token_cache_path.read_text())
            token = data.get("token") if isinstance(data, dict) else None
            if token:
                self._token = token
        except Exception:
            # Ignore cache errors; we'll re-authenticate.
            self._token = None

    def _save_cached_token(self, token: str) -> None:
        if not self._token_cache_path:
            return
        try:
            self._token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._token_cache_path.write_text(json.dumps({"token": token}))
            self._token_cache_path.chmod(0o600)
        except Exception:
            # Best-effort cache; auth still works without it.
            return

    def _authenticate(self) -> str:
        """Obtain a bearer token using V1 Basic Auth + form data login."""
        credentials = base64.b64encode(f"{self.email}:{self.password}".encode()).decode()
        response = httpx.post(
            f"{BASE_URL}/v1/account/login/",
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"email": self.email, "password": self.password},
            timeout=30,
        )
        response.raise_for_status()
        self._token = response.json()["result"]["token"]
        self._save_cached_token(self._token)
        return self._token

    def _get_token(self) -> str:
        if not self._token:
            self._authenticate()
        return self._token  # type: ignore[return-value]

    def _request(self, method: str, path: str, **kwargs) -> dict:
        """Make an authenticated request, retrying once on 401."""
        token = self._get_token()
        kwargs.setdefault("timeout", 30)
        response = _send(
            method,
            f"{BASE_URL}{path}",
            {"Authorization": f"Bearer {token}"},
            **kwargs,
        )
        if response.status_code == 401:
            self._token = None
            token = self._authenticate()
            response = _send(
                method,
                f"{BASE_URL}{path}",
                {"Authorization": f"Bearer {token}"},
                **kwargs,
            )
        response.raise_for_status()

        content = response.content
        if content[:2] == b"\x1f\x8b":
            content = gzip.decompress(content)
        return json.loads(content)

    def _post_gzip_array(self, path: str, items: list[dict]) -> dict:
        """POST a gzip-compressed JSON array as Paprika multipart data."""
        payload = gzip.compress(json.dumps(items).encode("utf-8"))
        return self._request("POST", path, files={"data": ("data", payload)})

    def _post_gzip_object(self, path: str, item: dict) -> dict:
        """POST a gzip-compressed JSON object as Paprika multipart data."""
        payload = gzip.compress(json.dumps(item).encode("utf-8"))
        return self._request("POST", path, files={"data": ("data", payload)})

    def save_collection(self, path: str, items: list[dict]) -> dict:
        """Create, update or soft-delete full records in one collection.

        Paprika replaces the whole record on every write, so each dict must
        be a complete record (a soft delete is the full record with
        ``deleted: True``). An empty list is a no-op and sends no request.
        """
        if not items:
            return {"result": True}
        response = self._post_gzip_array(path, items)
        if response.get("result") is not True:
            raise RuntimeError(
                f"Paprika did not accept the collection change at {path}: {response!r}"
            )
        return response

    # --- Public API methods ---

    def get_sync_status(self) -> dict:
        """Return change counters for all Paprika resource types."""
        return self._request("GET", "/v2/sync/status/")["result"]

    def list_recipes(self, timeout: float | None = None) -> list:
        """Return lightweight list of {uid, hash} pairs for all recipes."""
        kwargs = {} if timeout is None else {"timeout": timeout}
        return self._request("GET", "/v2/sync/recipes/", **kwargs)["result"]

    def get_recipe(self, uid: str, timeout: float | None = None) -> dict:
        """Return full details for a single recipe by UID."""
        kwargs = {} if timeout is None else {"timeout": timeout}
        return self._request("GET", f"/v2/sync/recipe/{uid}/", **kwargs)["result"]

    def save_recipe(self, recipe: dict) -> dict:
        """Create, update or trash ONE recipe using the per-uid endpoint.

        Paprika's sync API has no bulk recipe write (POST /v2/sync/recipes/
        returns 500): the full recipe object (not an array) is gzipped and
        POSTed to ``/v2/sync/recipe/<uid>/``. Every field is required —
        Paprika replaces the whole recipe.
        """
        uid = str(recipe.get("uid") or "").strip()
        if not uid:
            raise ValueError("recipe record must carry a non-empty uid")
        response = self._post_gzip_object(f"/v2/sync/recipe/{uid}/", recipe)
        if response.get("result") is not True:
            raise RuntimeError(
                f"Paprika did not accept the recipe change: {response!r}"
            )
        return response

    def list_categories(self, timeout: float | None = None) -> list:
        """Return all recipe categories."""
        kwargs = {} if timeout is None else {"timeout": timeout}
        return self._request("GET", "/v2/sync/categories/", **kwargs)["result"]

    def save_categories(self, items: list[dict]) -> dict:
        """Create, update or soft-delete recipe categories (full records)."""
        return self.save_collection("/v2/sync/categories/", items)

    def list_grocery_lists(self) -> list:
        """Return all grocery lists."""
        return self._request("GET", "/v2/sync/grocerylists/")["result"]

    def save_grocery_lists(self, lists: list[dict]) -> dict:
        """Create, update or soft-delete grocery lists (full records)."""
        return self.save_collection("/v2/sync/grocerylists/", lists)

    def list_grocery_items(self) -> list:
        """Return all grocery items across all lists."""
        return self._request("GET", "/v2/sync/groceries/")["result"]

    def list_grocery_aisles(self) -> list:
        """Return the account's aisle table (uid, name, order_flag)."""
        return self._request("GET", "/v2/sync/groceryaisles/")["result"]

    def save_grocery_aisles(self, aisles: list[dict]) -> dict:
        """Create, update or soft-delete grocery aisles (full records)."""
        return self.save_collection("/v2/sync/groceryaisles/", aisles)

    def list_pantry_items(self) -> list:
        """Return the account's pantry inventory items.

        Live records (measured 2026-12-28, 14 items) carry uid, ingredient,
        quantity, aisle, aisle_uid, in_stock, has_expiration,
        expiration_date, purchase_date, location_uid and notes. There is no
        name, purchased or order_flag field, whatever the upstream
        openapi.yaml PantryItem schema says; `ingredient` is the item name.
        """
        return self._request("GET", "/v2/sync/pantry/")["result"]

    def save_pantry_items(self, items: list[dict]) -> dict:
        """Create, update or soft-delete pantry items (full records)."""
        return self.save_collection("/v2/sync/pantry/", items)

    def save_grocery_items(self, items: list[dict]) -> dict:
        """Create, update or soft-delete grocery items (full records).

        Each dict must be a complete record: Paprika replaces the whole entry.
        Set ``deleted: True`` to remove it from the list.
        """
        return self.save_collection("/v2/sync/groceries/", items)

    def list_meal_plans(self) -> list:
        """Return all meal plan entries."""
        return self._request("GET", "/v2/sync/meals/")["result"]

    def list_meal_types(self) -> list:
        """Return the account's meal types (built-in and custom)."""
        return self._request("GET", "/v2/sync/mealtypes/")["result"]

    def save_meal_types(self, types: list[dict]) -> dict:
        """Create, update or soft-delete meal types (full records)."""
        return self.save_collection("/v2/sync/mealtypes/", types)

    def save_meal_plans(self, meals: list[dict]) -> dict:
        """Create, update or soft-delete meal plan entries.

        Each dict must be a complete record: Paprika replaces the whole entry.
        Set ``deleted: True`` to remove it from the plan.
        """
        return self.save_collection("/v2/sync/meals/", meals)

    def list_menus(self) -> list:
        """Return all saved menus."""
        return self._request("GET", "/v2/sync/menus/")["result"]

    def save_menus(self, menus: list[dict]) -> dict:
        """Create, update or soft-delete saved menus (full records)."""
        return self.save_collection("/v2/sync/menus/", menus)

    def list_menu_items(self) -> list:
        """Return all items across all saved menus."""
        return self._request("GET", "/v2/sync/menuitems/")["result"]

    def save_menu_items(self, items: list[dict]) -> dict:
        """Create, update or soft-delete saved-menu items (full records)."""
        return self.save_collection("/v2/sync/menuitems/", items)

    def create_menu(
        self,
        name: str,
        days: int,
        notes: str = "",
        order_flag: int = 0,
    ) -> dict:
        """Create a saved menu and return the response plus the new record."""
        menu = {
            "uid": str(uuid.uuid4()).upper(),
            "name": name,
            "notes": notes,
            "days": days,
            "order_flag": order_flag,
            "deleted": False,
        }
        response = self.save_menus([menu])
        return {"result": response.get("result"), "menu": menu}

    def create_menu_item(
        self,
        menu_uid: str,
        name: str,
        day: int,
        recipe_uid: str | None = None,
        order_flag: int = 0,
        type_uid: str = "",
        scale: str | None = None,
        is_ingredient: bool = False,
    ) -> dict:
        """Create a saved-menu item and return the response plus the record."""
        item = {
            "uid": str(uuid.uuid4()).upper(),
            "menu_uid": menu_uid,
            "recipe_uid": recipe_uid,
            "name": name,
            "day": day,
            "order_flag": order_flag,
            "type_uid": type_uid,
            "scale": scale,
            "is_ingredient": is_ingredient,
            "deleted": False,
        }
        response = self.save_menu_items([item])
        return {"result": response.get("result"), "menu_item": item}

    def create_grocery_item(
        self,
        list_uid: str,
        name: str,
        quantity: str | None = None,
        instruction: str | None = None,
        purchased: bool = False,
        ingredient: str | None = None,
        order_flag: int = 0,
        separate: bool = False,
        recipe_uid: str | None = None,
        aisle: str | None = None,
        aisle_uid: str = "",
    ) -> dict:
        """Create a new grocery item on the specified list.

        ``aisle`` is the item's aisle name; omitted means no aisle. The caller
        resolves a known aisle name to the account's own text and uid first
        (see ``planning.normalize_aisle``), because a live record carries both.
        """
        item = {
            "uid": str(uuid.uuid4()).upper(),
            "recipe_uid": recipe_uid,
            "name": name,
            "order_flag": order_flag,
            "purchased": purchased,
            "aisle": aisle or "",
            "aisle_uid": aisle_uid,
            "ingredient": ingredient if ingredient is not None else name.lower(),
            "recipe": None,
            "instruction": instruction or "",
            "quantity": quantity or "",
            "separate": separate,
            "list_uid": list_uid,
        }
        return self.save_grocery_items([item])

