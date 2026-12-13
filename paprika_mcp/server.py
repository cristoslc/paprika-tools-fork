from fastmcp import FastMCP

from .client import PaprikaClient
from .config import get_settings, token_cache_path
from .recipe_index import RecipeIndex

mcp = FastMCP("Paprika Recipe Manager")

MEAL_TYPES = {0: "Breakfast", 1: "Lunch", 2: "Dinner", 3: "Snack"}


def _client() -> PaprikaClient:
    settings = get_settings()
    return PaprikaClient(
        email=settings.paprika_email,
        password=settings.paprika_password,
        token_cache_path=token_cache_path(),
    )


# One process-wide index. The stdio entrypoint starts its background warm-up;
# tests and imports stay side-effect free until a tool is called.
_recipe_index = RecipeIndex(_client)


def start_recipe_index() -> None:
    """Start the background recipe-index warm-up (called by stdio_server)."""
    _recipe_index.start()


@mcp.tool()
def get_sync_status() -> dict:
    """Get sync status counters for all Paprika resource types.

    Returns change counters (not total counts) that increment on each
    modification. Useful for detecting which resource types have changed
    since the last sync.
    """
    return _client().get_sync_status()


@mcp.tool()
def list_recipes() -> list[dict]:
    """List all recipes as lightweight {uid, hash} pairs.

    This is the sync/change-detection surface, not a browsing surface: it
    returns only uid and hash for each recipe. Use search_recipes(query,
    category) or list_recipes_summary() for name/category/timing data, and
    get_recipe(uid) for full details. The hash detects changes; it is not a
    stable id.
    """
    return _client().list_recipes()


@mcp.tool()
def search_recipes(
    query: str | None = None,
    category: str | None = None,
    max_results: int = 10,
) -> dict:
    """Search the household recipe library and return actionable cards.

    Use this instead of list_recipes + get_recipe when looking for recipes.
    Matching is case-insensitive: every whitespace-separated query term must
    appear in the recipe name, category names, ingredient text, or source.
    `category` is an exact case-insensitive category name (see
    list_categories); it can be combined with `query`. Trashed recipes are
    excluded. At least one of query/category is required.

    Each result card carries uid, name, categories, rating, total_time,
    servings, difficulty, the first few ingredient lines, and source. Use
    get_recipe(uid) for full directions. `total_matches` counts all matches;
    `count` is how many cards are returned (capped by max_results, 1-50).

    The index warms in the background after a server start. When `complete`
    is false, `note` states how many recipes are indexed/pending and the
    results may be incomplete — say so rather than treating them as the
    whole library.
    """
    return _recipe_index.search(
        query=query, category=category, max_results=max_results
    )


@mcp.tool()
def list_recipes_summary(
    category: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """Browse recipe summaries (name, categories, timing) without N fetches.

    Returns paginated summaries sorted by name: uid, name, categories,
    rating, difficulty, prep/cook/total time, servings, source, and hash.
    `category` is an exact case-insensitive category name. Trashed recipes
    are excluded. Use get_recipe(uid) for ingredients and directions.

    The index warms in the background after a server start. When `complete`
    is false, `note` states how many recipes are indexed/pending and the
    page may be incomplete.
    """
    return _recipe_index.list_summaries(
        category=category, limit=limit, offset=offset
    )


@mcp.tool()
def get_recipe(uid: str) -> dict:
    """Get full details for a specific recipe by its UID.

    Returns the complete recipe object including name, ingredients, directions,
    notes, nutrition, timing, rating, categories, source, and metadata.

    Args:
        uid: The recipe's unique identifier (uppercase UUID4 format).
    """
    return _client().get_recipe(uid)


@mcp.tool()
def list_categories() -> list[dict]:
    """List all recipe categories.

    Returns category uid, name, order_flag, and parent_uid (for nested categories).
    Recipe objects reference categories by name, not UID.
    """
    return _client().list_categories()


@mcp.tool()
def list_grocery_lists() -> list[dict]:
    """List all grocery lists.

    Returns each list's uid, name, order_flag, is_default, and reminders_list fields.
    Use the uid from this response to filter grocery items by list.
    """
    return _client().list_grocery_lists()


@mcp.tool()
def list_grocery_items(list_uid: str, include_checked: bool = False) -> list[dict]:
    """List grocery items for a specific grocery list.

    Returns items with name, quantity, ingredient, aisle, purchased status,
    recipe reference, and list membership.

    Args:
        list_uid: Grocery list UID to filter items.
        include_checked: Include checked/purchased items when true.
    """
    items = _client().list_grocery_items()
    items = [item for item in items if item.get("list_uid") == list_uid]
    if not include_checked:
        items = [item for item in items if not item.get("purchased")]
    return items


@mcp.tool()
def list_meal_plans(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """List meal plan entries, optionally filtered by date range.

    Returns meal entries with name, date, meal type, and optional recipe reference.
    Each entry includes a human-readable meal_type_name field in addition to the
    numeric type field (0=Breakfast, 1=Lunch, 2=Dinner, 3=Snack).

    Args:
        start_date: Optional start date (YYYY-MM-DD) inclusive.
        end_date: Optional end date (YYYY-MM-DD) inclusive.
    """
    meals = _client().list_meal_plans()
    if start_date or end_date:
        from datetime import date

        start = date.fromisoformat(start_date) if start_date else None
        end = date.fromisoformat(end_date) if end_date else None

        filtered: list[dict] = []
        for meal in meals:
            meal_date_str = meal.get("date", "").split(" ")[0]
            try:
                meal_date = date.fromisoformat(meal_date_str)
            except Exception:
                continue
            if start and meal_date < start:
                continue
            if end and meal_date > end:
                continue
            filtered.append(meal)
        meals = filtered
    for meal in meals:
        meal["meal_type_name"] = MEAL_TYPES.get(meal.get("type"), "Unknown")
    return meals


@mcp.tool()
def get_meals_for_date(date: str) -> list[dict]:
    """Get meal plan entries for a specific date (YYYY-MM-DD).

    Returns meals scheduled on the given date with an added meal_type_name field.
    """
    meals = _client().list_meal_plans()
    filtered: list[dict] = []
    for meal in meals:
        meal_date = meal.get("date", "").split(" ")[0]
        if meal_date == date:
            meal["meal_type_name"] = MEAL_TYPES.get(meal.get("type"), "Unknown")
            filtered.append(meal)
    return filtered


@mcp.tool()
def add_grocery_item(
    list_uid: str,
    name: str,
    quantity: str | None = None,
    instruction: str | None = None,
    purchased: bool = False,
    ingredient: str | None = None,
    order_flag: int = 0,
    separate: bool = False,
    recipe_uid: str | None = None,
) -> dict:
    """Add a grocery item to a specific list.

    Requires list_uid. If ingredient is not provided, it defaults to name.lower().
    """
    return _client().create_grocery_item(
        list_uid=list_uid,
        name=name,
        quantity=quantity,
        instruction=instruction,
        purchased=purchased,
        ingredient=ingredient,
        order_flag=order_flag,
        separate=separate,
        recipe_uid=recipe_uid,
    )


def main() -> None:
    settings = get_settings()
    mcp.run(transport="http", host="127.0.0.1", port=settings.paprika_port)


if __name__ == "__main__":
    main()
