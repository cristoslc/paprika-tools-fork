from fastmcp import FastMCP

from .client import PaprikaClient
from .config import get_settings, token_cache_path
from . import planning
from .recipe_index import RecipeIndex, snapshot_path

mcp = FastMCP("Paprika Recipe Manager")


def _client() -> PaprikaClient:
    settings = get_settings()
    return PaprikaClient(
        email=settings.paprika_email,
        password=settings.paprika_password,
        token_cache_path=token_cache_path(),
    )


# One process-wide index. The stdio entrypoint loads any saved snapshot and
# starts its background refresh; tests and imports stay side-effect free
# until a tool is called. With no mounted volume there is no snapshot path
# and the index stays memory-only.
_recipe_index = RecipeIndex(_client, snapshot_path=snapshot_path())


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
    whole library. After a restart the server first answers from its saved
    index (`index_source` is "snapshot") while it re-checks every recipe in
    the background. `refreshed_at` is when the index was last compared with
    Paprika (epoch seconds) and `snapshot_recipes` is how many recipes the
    saved file supplied at start.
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
    page may be incomplete. After a restart the server first answers from
    its saved index (`index_source` is "snapshot") while it re-checks every
    recipe in the background.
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
    Soft-deleted categories are excluded. Recipe objects reference categories by
    name, not UID.
    """
    return planning.active(_client().list_categories())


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
    items = planning.active(_client().list_grocery_items())
    items = [item for item in items if item.get("list_uid") == list_uid]
    if not include_checked:
        items = [item for item in items if not item.get("purchased")]
    return items


@mcp.tool()
def list_grocery_aisles() -> list[dict]:
    """List the account's grocery aisle table (uid, name, order_flag).

    Soft-deleted aisles are excluded. Use an aisle's `name` with
    add_grocery_item or update_grocery_item (`aisle`); a name that matches one
    of these rows is stored on the item with that row's text and uid.
    """
    return planning.active(_client().list_grocery_aisles())


@mcp.tool()
def list_pantry_items(include_out_of_stock: bool = False) -> list[dict]:
    """List the household's pantry inventory: what is already at home.

    Live records carry uid, ingredient, quantity, aisle, aisle_uid,
    in_stock, has_expiration, expiration_date, purchase_date, location_uid
    and notes. There is no `name` field: `ingredient` is the item name and
    the lower-case shopping key. Soft-deleted items are excluded. Edit one
    item with update_pantry_item by uid, create one with create_pantry_item,
    or remove one with delete_pantry_item.

    Args:
        include_out_of_stock: Include items marked not in stock when true.
            An item whose record omits in_stock is listed, because a missing
            flag is unknown state rather than an out-of-stock claim.
    """
    items = planning.active(_client().list_pantry_items())
    if not include_out_of_stock:
        items = [item for item in items if item.get("in_stock", True)]
    return items


@mcp.tool()
def list_meal_plans(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """List meal plan entries, optionally filtered by date range.

    Returns meal entries with name, date, meal type, and optional recipe reference.
    Soft-deleted entries are excluded. Each entry includes a human-readable
    meal_type_name field, taken from the account's meal types (see
    list_meal_types) so custom types are named correctly; the numeric type
    field cannot tell a custom type from Breakfast.

    Args:
        start_date: Optional start date (YYYY-MM-DD) inclusive.
        end_date: Optional end date (YYYY-MM-DD) inclusive.
    """
    client = _client()
    meals = planning.active(client.list_meal_plans())
    names_by_uid = planning.meal_type_names(client.list_meal_types())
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
        meal["meal_type_name"] = planning.meal_type_label(meal, names_by_uid)
    return meals


@mcp.tool()
def get_meals_for_date(date: str) -> list[dict]:
    """Get meal plan entries for a specific date (YYYY-MM-DD).

    Returns meals scheduled on the given date with an added meal_type_name
    field, taken from the account's meal types so custom types are named
    correctly. Soft-deleted entries are excluded. When more than one entry
    shares a meal type on this date, all are returned: use the uid of the
    one you mean when calling update_meal_plan_entry or
    delete_meal_plan_entry.
    """
    client = _client()
    meals = planning.active(client.list_meal_plans())
    names_by_uid = planning.meal_type_names(client.list_meal_types())
    filtered: list[dict] = []
    for meal in meals:
        meal_date = meal.get("date", "").split(" ")[0]
        if meal_date == date:
            meal["meal_type_name"] = planning.meal_type_label(meal, names_by_uid)
            filtered.append(meal)
    return filtered


# --- grocery, meal-plan and saved-menu write helpers ---
# Safety rules for this shared household account: every write targets ONE
# explicit uid (or creates one record), an ambiguous target returns its
# candidates instead of a guess, and every successful write returns the
# changed object so the caller can confirm what happened.

def _meal_type_for(client: PaprikaClient, name: str | None) -> tuple[dict | None, dict | None]:
    types = client.list_meal_types()
    match, candidates = planning.resolve_meal_type(types, name)
    if match is not None:
        return match, None
    available = sorted(str(t.get("name")) for t in planning.active(types))
    if candidates:
        return None, {
            "error": "ambiguous_meal_type",
            "requested": name,
            "candidates": planning.meal_type_candidates(candidates),
            "available": available,
        }
    return None, {
        "error": "unknown_meal_type",
        "requested": name,
        "available": available,
    }


def _recipe_for(client: PaprikaClient, recipe_uid: str | None) -> tuple[dict | None, dict | None]:
    uid = str(recipe_uid or "").strip()
    if not uid:
        return None, None
    try:
        recipe = client.get_recipe(uid)
    except Exception as exc:
        return None, {
            "error": "recipe_lookup_failed",
            "recipe_uid": uid,
            "detail": type(exc).__name__,
        }
    if not recipe or recipe.get("in_trash"):
        return None, {"error": "recipe_not_found", "recipe_uid": uid}
    return recipe, None


def _in_same_slot(meal: dict, meal_type: dict) -> bool:
    type_uid = str(meal_type.get("uid") or "")
    if type_uid and str(meal.get("type_uid") or "") == type_uid:
        return True
    return not meal.get("type_uid") and meal.get("type") == planning.meal_type_number(meal_type)


@mcp.tool()
def list_meal_types() -> list[dict]:
    """List the account's meal types (Breakfast, Lunch, Dinner, Snacks, custom).

    Soft-deleted meal types are excluded. Use the `name` as the meal_type
    argument of the meal-plan write tools. The four built-in types are
    identified by their fixed built-in uids and cannot be edited or deleted;
    custom meal types (including ones Paprika stores with original_type 0 or
    null) can be changed with update_meal_type or removed with
    delete_meal_type.
    """
    return planning.active(_client().list_meal_types())


@mcp.tool()
def create_meal_plan_entry(
    date: str,
    meal_type: str = "Dinner",
    name: str | None = None,
    recipe_uid: str | None = None,
    order_flag: int | None = None,
) -> dict:
    """Create ONE meal plan entry and return the created entry.

    Args:
        date: YYYY-MM-DD.
        meal_type: meal-type name from list_meal_types (default Dinner). An
            ambiguous or unknown name returns candidates/available names and
            creates nothing.
        name: display name; omitted with recipe_uid uses the recipe's name.
        recipe_uid: optional recipe to link (a text-only entry when omitted).
        order_flag: optional display order; omitted uses the next free slot.
    """
    client = _client()
    meal_type_record, error = _meal_type_for(client, meal_type)
    if error is not None:
        return error
    recipe, error = _recipe_for(client, recipe_uid)
    if error is not None:
        return error
    entry_name = (name or "").strip() or (
        str(recipe.get("name") or "") if recipe is not None else ""
    )
    if not entry_name:
        return {"error": "name_required", "detail": "give name or a valid recipe_uid"}
    day = planning.parse_date(date)
    linked_uid = str(recipe.get("uid")) if recipe is not None else None
    if order_flag is None:
        same_slot = [
            m
            for m in planning.active(client.list_meal_plans())
            if str(m.get("date", "")).split(" ")[0] == day.isoformat()
            and _in_same_slot(m, meal_type_record)
        ]
        order_flag = max((m.get("order_flag") or 0 for m in same_slot), default=-1) + 1
    record = planning.create_meal_record(
        date=date,
        meal_type=meal_type_record,
        name=entry_name,
        recipe_uid=linked_uid,
        order_flag=order_flag,
    )
    client.save_meal_plans([record])
    return {"result": True, "meal": record}


@mcp.tool()
def update_meal_plan_entry(
    uid: str,
    date: str | None = None,
    meal_type: str | None = None,
    name: str | None = None,
    recipe_uid: str | None = None,
    clear_recipe: bool = False,
    order_flag: int | None = None,
    scale: str | None = None,
    is_ingredient: bool | None = None,
) -> dict:
    """Edit ONE meal plan entry by uid and return the changed entry.

    Only the supplied fields change; the rest of the entry is preserved,
    including scale, is_ingredient and every other key of the live record.
    `scale=""` clears the scale to null and `is_ingredient` must be true or
    false. An unknown uid returns not_found and writes nothing.

    Args:
        uid: the entry uid from list_meal_plans/get_meals_for_date.
        date: new date (YYYY-MM-DD).
        meal_type: new meal-type name (see list_meal_types).
        name: new display name.
        recipe_uid: new recipe to link; when name is omitted the linked
            recipe's name is used.
        clear_recipe: true to remove the recipe link (text-only entry).
        order_flag: new display order.
        scale: new serving scale; "" clears it to null.
        is_ingredient: whether the entry is an ingredient (true or false).
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_meal_plans()), uid, "meal plan entry"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    meal_type_record = None
    if meal_type:
        meal_type_record, error = _meal_type_for(client, meal_type)
        if error is not None:
            return error
    recipe = None
    new_recipe_uid = planning.UNSET
    if clear_recipe:
        new_recipe_uid = None
    elif recipe_uid:
        recipe, error = _recipe_for(client, recipe_uid)
        if error is not None:
            return error
        new_recipe_uid = str(recipe.get("uid")) if recipe is not None else None
    new_name = name
    if recipe is not None and name is None:
        new_name = str(recipe.get("name") or "") or None
    try:
        record = planning.update_meal_record(
            existing,
            date=date,
            meal_type=meal_type_record,
            name=new_name,
            recipe_uid=new_recipe_uid,
            order_flag=order_flag,
            scale=scale,
            is_ingredient=is_ingredient,
        )
    except ValueError as exc:
        return {"error": "invalid_meal_plan_entry", "detail": str(exc)}
    client.save_meal_plans([record])
    return {"result": True, "meal": record}


@mcp.tool()
def delete_meal_plan_entry(uid: str) -> dict:
    """Delete ONE meal plan entry by uid (soft delete) and return it.

    The recipe itself is never touched. There is no bulk or by-filter delete.
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_meal_plans()), uid, "meal plan entry"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    record = planning.mark_deleted(existing)
    client.save_meal_plans([record])
    return {"result": True, "meal": record}


@mcp.tool()
def list_menus() -> list[dict]:
    """List saved menus (uid, name, notes, days, order_flag)."""
    return planning.active(_client().list_menus())


@mcp.tool()
def list_menu_items(menu_uid: str | None = None) -> list[dict]:
    """List saved-menu items; `menu_uid` narrows to one menu.

    Items carry uid, menu_uid, recipe_uid, name, day (one-based), order_flag,
    type_uid, scale and is_ingredient. Only items of a menu that still exists
    are listed, so a deleted menu leaves no items behind. A `menu_uid` that
    is not a saved menu returns not_found.
    """
    client = _client()
    menus = client.list_menus()
    live_uids = {str(menu.get("uid")) for menu in planning.active(menus)}
    if menu_uid is not None and str(menu_uid) not in live_uids:
        return {"error": "not_found", "detail": f"menu '{menu_uid}' not found"}
    items = planning.items_of_active_menus(client.list_menu_items(), menus)
    if menu_uid is not None:
        items = [i for i in items if str(i.get("menu_uid")) == str(menu_uid)]
    return items


@mcp.tool()
def create_menu(name: str, days: int, notes: str = "", order_flag: int = 0) -> dict:
    """Create ONE saved menu and return it.

    A menu name that already exists (case-insensitive) creates nothing and
    returns the existing candidates, because a duplicate name would make
    later name-based references ambiguous.
    """
    client = _client()
    duplicates = planning.duplicate_named(client.list_menus(), name)
    if duplicates:
        return {"error": "duplicate_menu_name", "name": name, "candidates": duplicates}
    try:
        menu = planning.create_menu_record(
            name=name, days=days, notes=notes, order_flag=order_flag
        )
    except ValueError as exc:
        return {"error": "invalid_menu", "detail": str(exc)}
    client.save_menus([menu])
    return {"result": True, "menu": menu}


@mcp.tool()
def rename_menu(uid: str, name: str) -> dict:
    """Rename ONE saved menu by uid and return the changed menu.

    A new name that already belongs to another menu returns candidates and
    changes nothing.
    """
    client = _client()
    menus = client.list_menus()
    try:
        existing = planning.find_by_uid(planning.active(menus), uid, "menu")
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    duplicates = planning.duplicate_named(menus, name, exclude_uid=uid)
    if duplicates:
        return {"error": "duplicate_menu_name", "name": name, "candidates": duplicates}
    try:
        record = planning.rename_menu_record(existing, name)
    except ValueError as exc:
        return {"error": "invalid_menu", "detail": str(exc)}
    client.save_menus([record])
    return {"result": True, "menu": record}


@mcp.tool()
def update_menu(
    uid: str,
    days: int | None = None,
    notes: str | None = None,
    order_flag: int | None = None,
) -> dict:
    """Edit ONE saved menu's days, notes or order_flag by uid; return it.

    Only the supplied fields change; the menu's uid, name and every other
    live key survive. Renaming is rename_menu's job. `days` cannot shrink
    below the highest day of an active item in this menu: the call returns
    invalid_menu with the blocking day (and `blocking_day`) and writes
    nothing, so move or remove that item first. Soft-deleted items do not
    block shortening. An unknown uid returns not_found and writes nothing;
    naming no field returns no_changes.

    Args:
        uid: the menu uid from list_menus.
        days: new menu length (whole number of days, at least 1).
        notes: new notes text; "" clears it.
        order_flag: new display order.
    """
    client = _client()
    menus = client.list_menus()
    try:
        existing = planning.find_by_uid(planning.active(menus), uid, "menu")
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    if days is None and notes is None and order_flag is None:
        return {
            "error": "no_changes",
            "detail": "update_menu needs at least one field to change",
        }
    highest_item_day: int | None = None
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, int):
            return {
                "error": "invalid_menu",
                "detail": "days must be a whole number",
            }
        if days < 1:
            return {"error": "invalid_menu", "detail": "days must be at least 1"}
        highest_item_day = planning.highest_menu_item_day(
            client.list_menu_items(), str(uid)
        )
        if days < highest_item_day:
            return {
                "error": "invalid_menu",
                "detail": (
                    f"menu '{uid}' has an active item on day {highest_item_day}; "
                    f"days cannot be less than {highest_item_day}"
                ),
                "blocking_day": highest_item_day,
            }
    try:
        record = planning.update_menu_record(
            existing,
            days=days,
            notes=notes,
            order_flag=order_flag,
            highest_item_day=highest_item_day,
        )
    except ValueError as exc:
        return {"error": "invalid_menu", "detail": str(exc)}
    client.save_menus([record])
    return {"result": True, "menu": record}


@mcp.tool()
def delete_menu(uid: str) -> dict:
    """Delete ONE saved menu by uid (soft delete) and return it.

    Only the menu record is deleted; its items are not bulk-deleted. There is
    no bulk or by-filter delete.
    """
    client = _client()
    try:
        existing = planning.find_by_uid(planning.active(client.list_menus()), uid, "menu")
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    record = planning.mark_deleted(existing)
    client.save_menus([record])
    return {"result": True, "menu": record}


@mcp.tool()
def add_menu_item(
    menu_uid: str,
    name: str,
    day: int,
    recipe_uid: str | None = None,
    order_flag: int = 0,
    type_uid: str = "",
    scale: str | None = None,
    is_ingredient: bool = False,
) -> dict:
    """Add ONE item to ONE saved menu and return the created item.

    Args:
        menu_uid: containing menu (must exist).
        name: item display name.
        day: one-based day within the menu; a day past the menu's length
            creates nothing.
        recipe_uid: optional recipe to link (text-only when omitted).
        order_flag: display order within the day.
        type_uid: optional meal-type uid.
        scale: optional serving scale.
        is_ingredient: whether the entry is an ingredient.
    """
    client = _client()
    try:
        menu = planning.find_by_uid(planning.active(client.list_menus()), menu_uid, "menu")
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    days = menu.get("days")
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        return {
            "error": "invalid_menu_item",
            "detail": f"menu '{menu_uid}' has no usable length (days={days!r})",
        }
    recipe, error = _recipe_for(client, recipe_uid)
    if error is not None:
        return error
    linked_uid = str(recipe.get("uid")) if recipe is not None else None
    try:
        item = planning.create_menu_item_record(
            menu_uid=str(menu_uid),
            name=name,
            day=day,
            recipe_uid=linked_uid,
            order_flag=order_flag,
            type_uid=type_uid,
            scale=scale,
            is_ingredient=is_ingredient,
            menu_days=days,
        )
    except ValueError as exc:
        return {"error": "invalid_menu_item", "detail": str(exc)}
    client.save_menu_items([item])
    return {"result": True, "menu_item": item}


@mcp.tool()
def update_menu_item(
    uid: str,
    name: str | None = None,
    day: int | None = None,
    order_flag: int | None = None,
    recipe_uid: str | None = None,
    clear_recipe: bool = False,
    type_uid: str | None = None,
    scale: str | None = None,
    is_ingredient: bool | None = None,
    menu_uid: str | None = None,
) -> dict:
    """Edit ONE saved-menu item by uid and return the changed item.

    Only the supplied fields change; every other key of the live item survives
    (uid, menu_uid, recipe_uid, name, day, order_flag, type_uid, scale,
    is_ingredient and any unknown live key). A changed `day` must fit the
    menu's length. Passing `menu_uid` moves the item to that active menu;
    the final day (the supplied `day`, or the item's current day) must fit the
    target menu's days, or the call returns invalid_menu_item naming the day
    and the target length and writes nothing. An unknown item uid, or an
    unknown/deleted target menu, returns not_found and writes nothing.

    `recipe_uid` links an active recipe (the record's recipe_uid becomes the
    recipe's uid; the recipe itself is never modified), `clear_recipe=True`
    nulls the link and takes precedence over recipe_uid, an unknown recipe
    returns recipe_lookup_failed and a trashed one recipe_not_found, both
    writing nothing. `type_uid` sets the meal-type reference; `scale=""`
    clears the scale to null; `is_ingredient` must be true or false. Naming no
    field returns no_changes. There is no bulk update and no update by name.

    Args:
        uid: the menu item uid from list_menu_items.
        name: new item display name (must not be empty).
        day: new one-based day within the item's (or target) menu.
        order_flag: new display order within the day.
        recipe_uid: link an active recipe by uid.
        clear_recipe: true to remove the recipe link (null).
        type_uid: new meal-type uid; "" clears it.
        scale: new serving scale; "" clears it.
        is_ingredient: whether the entry is an ingredient (true or false).
        menu_uid: move the item to another active saved menu.
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_menu_items()), uid, "menu item"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    recipe_text = str(recipe_uid or "").strip()
    has_recipe_change = clear_recipe or bool(recipe_text)
    if (
        name is None
        and day is None
        and order_flag is None
        and not has_recipe_change
        and type_uid is None
        and scale is None
        and is_ingredient is None
        and menu_uid is None
    ):
        return {
            "error": "no_changes",
            "detail": "update_menu_item needs at least one field to change",
        }
    menus = client.list_menus()
    target_menu_uid: str | None = None
    menu_days: int | None = None
    if menu_uid is not None or day is not None:
        lookup_uid = str(menu_uid) if menu_uid is not None else str(existing.get("menu_uid"))
        try:
            menu = planning.find_by_uid(planning.active(menus), lookup_uid, "menu")
        except ValueError as exc:
            return {"error": "not_found", "detail": str(exc)}
        menu_days_value = menu.get("days")
        if (
            isinstance(menu_days_value, bool)
            or not isinstance(menu_days_value, int)
            or menu_days_value < 1
        ):
            return {
                "error": "invalid_menu_item",
                "detail": (
                    f"menu '{lookup_uid}' has no usable length "
                    f"(days={menu_days_value!r})"
                ),
            }
        if day is not None:
            if isinstance(day, bool) or not isinstance(day, int) or day < 1:
                return {
                    "error": "invalid_menu_item",
                    "detail": "day must be a whole number of at least 1",
                }
        effective_day = day if day is not None else existing.get("day")
        if (
            isinstance(effective_day, bool)
            or not isinstance(effective_day, int)
            or effective_day < 1
        ):
            return {
                "error": "invalid_menu_item",
                "detail": (
                    f"item day {effective_day!r} is not a valid day in the "
                    "target menu"
                ),
            }
        if effective_day > menu_days_value:
            return {
                "error": "invalid_menu_item",
                "detail": (
                    f"day {effective_day} is past the end of this menu, "
                    f"which has {menu_days_value} days"
                ),
            }
        menu_days = menu_days_value
        if menu_uid is not None:
            target_menu_uid = str(menu.get("uid"))
    new_recipe_uid: object = planning.UNSET
    if clear_recipe:
        new_recipe_uid = None
    elif recipe_text:
        recipe, error = _recipe_for(client, recipe_text)
        if error is not None:
            return error
        new_recipe_uid = str(recipe.get("uid"))
    try:
        record = planning.update_menu_item_record(
            existing,
            name=name,
            day=day,
            order_flag=order_flag,
            recipe_uid=new_recipe_uid,
            type_uid=type_uid,
            scale=scale,
            is_ingredient=is_ingredient,
            menu_uid=target_menu_uid,
            menu_days=menu_days,
        )
    except ValueError as exc:
        return {"error": "invalid_menu_item", "detail": str(exc)}
    client.save_menu_items([record])
    return {"result": True, "menu_item": record}


@mcp.tool()
def remove_menu_item(uid: str) -> dict:
    """Remove ONE saved-menu item by uid (soft delete) and return it.

    The recipe itself is never touched. There is no bulk or by-filter delete.
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_menu_items()), uid, "menu item"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    record = planning.mark_deleted(existing)
    client.save_menu_items([record])
    return {"result": True, "menu_item": record}


@mcp.tool()
def add_grocery_item(
    list_uid: str,
    name: str,
    quantity: str | None = None,
    instruction: str | None = None,
    aisle: str | None = None,
    purchased: bool = False,
    ingredient: str | None = None,
    order_flag: int = 0,
    separate: bool = False,
    recipe_uid: str | None = None,
) -> dict:
    """Add a grocery item to a specific list.

    Requires list_uid. If ingredient is not provided, it defaults to name.lower().
    `aisle` is the item's aisle name on that list; omitted (or empty) means no
    aisle. A name that matches one of the account's aisles (see
    list_grocery_aisles) is stored the household's own way, with that aisle's
    uid, so the list groups it there; any other text is stored as given.
    """
    client = _client()
    aisle_text = (aisle or "").strip()
    aisle_uid = ""
    if aisle_text:
        aisle_text, aisle_uid = planning.normalize_aisle(
            client.list_grocery_aisles(), aisle_text
        )
    return client.create_grocery_item(
        list_uid=list_uid,
        name=name,
        quantity=quantity,
        instruction=instruction,
        purchased=purchased,
        ingredient=ingredient,
        order_flag=order_flag,
        separate=separate,
        recipe_uid=recipe_uid,
        aisle=aisle_text,
        aisle_uid=aisle_uid,
    )


@mcp.tool()
def update_grocery_item(
    uid: str,
    name: str | None = None,
    quantity: str | None = None,
    instruction: str | None = None,
    aisle: str | None = None,
    purchased: bool | None = None,
    ingredient: str | None = None,
    order_flag: int | None = None,
    separate: bool | None = None,
    list_uid: str | None = None,
    recipe_uid: str | None = None,
    clear_recipe: bool = False,
) -> dict:
    """Edit ONE grocery item by uid and return the changed item.

    Only the fields you pass change; every other field stays exactly as it is,
    including the item's list unless ``list_uid`` is passed, its recipe link
    unless ``recipe_uid``/``clear_recipe`` is passed, its ingredient text and
    whether it is already checked off. An empty string clears a text field
    (``quantity=""`` clears the quantity), and ``purchased=False`` or
    ``separate=False`` sets that field to false rather than leaving it alone.

    Args:
        uid: the item's uid from list_grocery_items.
        name: new item name.
        quantity: new quantity text.
        instruction: new instruction text (the note under the item).
        aisle: new aisle name; "" removes the aisle. A name that matches one of
            the account's aisles (see list_grocery_aisles) is stored with that
            aisle's uid.
        purchased: true to check the item off, false to uncheck it.
        ingredient: new ingredient text (the pantry-matching key).
        order_flag: new display order within the list.
        separate: whether the item is its own line rather than part of a group.
        list_uid: move the item to another grocery list. The target must be an
            active list from list_grocery_lists; moving is a list_uid edit
            because Paprika has no native move operation. Every other field
            survives the move.
        recipe_uid: link an active recipe from the recipe library. The record's
            recipe_uid is set to the recipe's uid and recipe to its name; the
            recipe itself is never modified.
        clear_recipe: true to remove the recipe link (both recipe_uid and
            recipe become null). Takes precedence over recipe_uid if both are
            passed.

    An unknown uid, or an item that has been deleted, returns not_found and
    changes nothing. An unknown or deleted list_uid returns not_found; a recipe
    that cannot be looked up returns recipe_lookup_failed and a trashed recipe
    returns recipe_not_found, both writing nothing. There is no bulk update and
    no update by name: ask for the uid from list_grocery_items first. To remove
    an item from the list, use delete_grocery_item(uid).
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_grocery_items()), uid, "grocery item"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    changes = {
        "name": name,
        "quantity": quantity,
        "instruction": instruction,
        "purchased": purchased,
        "ingredient": ingredient,
        "order_flag": order_flag,
        "separate": separate,
    }
    has_recipe_change = clear_recipe or bool(str(recipe_uid or "").strip())
    if (
        aisle is None
        and list_uid is None
        and all(value is None for value in changes.values())
        and not has_recipe_change
    ):
        return {
            "error": "no_changes",
            "detail": "update_grocery_item needs at least one field to change",
        }
    if list_uid is not None:
        try:
            planning.find_by_uid(
                planning.active(client.list_grocery_lists()), list_uid, "grocery list"
            )
        except ValueError as exc:
            return {"error": "not_found", "detail": str(exc)}
    aisle_text: str | None = None
    aisle_uid = ""
    if aisle is not None:
        aisle_text = aisle.strip()
        if aisle_text:
            aisle_text, aisle_uid = planning.normalize_aisle(
                client.list_grocery_aisles(), aisle_text
            )
    new_recipe_uid: object = planning.UNSET
    new_recipe: object = planning.UNSET
    if clear_recipe:
        new_recipe_uid = None
        new_recipe = None
    elif str(recipe_uid or "").strip():
        recipe, error = _recipe_for(client, recipe_uid)
        if error is not None:
            return error
        new_recipe_uid = str(recipe.get("uid"))
        new_recipe = str(recipe.get("name") or "") or None
    try:
        record = planning.update_grocery_record(
            existing,
            aisle=aisle_text,
            aisle_uid=aisle_uid,
            list_uid=list_uid,
            recipe_uid=new_recipe_uid,
            recipe=new_recipe,
            **changes,
        )
    except ValueError as exc:
        return {"error": "invalid_grocery_item", "detail": str(exc)}
    client.save_grocery_items([record])
    return {"result": True, "grocery_item": record}


@mcp.tool()
def delete_grocery_item(uid: str) -> dict:
    """Delete ONE grocery item by uid (soft delete) and return it.

    Paprika has no true DELETE endpoint for grocery items: the item's full
    record is re-POSTed with ``deleted: true``, which removes it from the list
    and from sync reads. This is not checking the item off (that is
    ``update_grocery_item(uid, purchased=True)``, which keeps it on the list).

    The recipe itself is never touched. There is no bulk or by-filter delete;
    ask for the uid from list_grocery_items first. An unknown uid, or an item
    that was already deleted, returns not_found and writes nothing.
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_grocery_items()), uid, "grocery item"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    record = planning.mark_deleted(existing)
    client.save_grocery_items([record])
    return {"result": True, "grocery_item": record}


# --- grocery list and aisle writes ---

@mcp.tool()
def create_grocery_list(
    name: str,
    order_flag: int | None = None,
    is_default: bool = False,
    reminders_list: str | None = None,
) -> dict:
    """Create ONE grocery list and return it.

    A name that already exists (case-insensitive) creates nothing and returns
    the existing candidates. Creating a second default list is refused while
    another active list is already default: the API's default-list invariant
    is unverified, so the tool refuses rather than guess. `order_flag` omitted
    appends after the highest active list; `reminders_list` omitted uses the
    list name.
    """
    client = _client()
    lists = client.list_grocery_lists()
    if is_default:
        defaults = [
            record for record in planning.active(lists) if record.get("is_default")
        ]
        if defaults:
            return {
                "error": "default_list_exists",
                "detail": (
                    "another active grocery list is already the default; "
                    "update that list's is_default first"
                ),
                "candidates": defaults,
            }
    duplicates = planning.duplicate_named(lists, name)
    if duplicates:
        return {
            "error": "duplicate_grocery_list_name",
            "name": name,
            "candidates": duplicates,
        }
    try:
        record = planning.create_grocery_list_record(
            name=name,
            order_flag=(
                planning.next_order_flag(lists) if order_flag is None else order_flag
            ),
            is_default=is_default,
            reminders_list=name.strip() if reminders_list is None else reminders_list,
        )
    except ValueError as exc:
        return {"error": "invalid_grocery_list", "detail": str(exc)}
    client.save_grocery_lists([record])
    return {"result": True, "grocery_list": record}


@mcp.tool()
def update_grocery_list(
    uid: str,
    name: str | None = None,
    order_flag: int | None = None,
    is_default: bool | None = None,
    reminders_list: str | None = None,
) -> dict:
    """Edit ONE grocery list by uid and return the changed list.

    Only the supplied fields change; every other field stays as it is. A new
    name that already belongs to another active list returns candidates and
    changes nothing. `is_default` is allowed to change here without touching
    another list, because the API's default-list invariant is unverified and
    this is the recovery path before deleting a default list.

    Args:
        uid: the list uid from list_grocery_lists.
        name: new list name (must not be empty).
        order_flag: new display order.
        is_default: true to mark this list default, false to clear the flag.
        reminders_list: new associated iOS Reminders list name.
    """
    client = _client()
    lists = client.list_grocery_lists()
    try:
        existing = planning.find_by_uid(planning.active(lists), uid, "grocery list")
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    if (
        name is None
        and order_flag is None
        and is_default is None
        and reminders_list is None
    ):
        return {
            "error": "no_changes",
            "detail": "update_grocery_list needs at least one field to change",
        }
    fields: dict = {}
    if name is not None:
        if not name.strip():
            return {
                "error": "invalid_grocery_list",
                "detail": "grocery list name must not be empty",
            }
        duplicates = planning.duplicate_named(lists, name, exclude_uid=uid)
        if duplicates:
            return {
                "error": "duplicate_grocery_list_name",
                "name": name,
                "candidates": duplicates,
            }
        fields["name"] = name.strip()
    if order_flag is not None:
        fields["order_flag"] = order_flag
    if is_default is not None:
        fields["is_default"] = is_default
    if reminders_list is not None:
        fields["reminders_list"] = reminders_list
    record = planning.update_record(existing, **fields)
    client.save_grocery_lists([record])
    return {"result": True, "grocery_list": record}


@mcp.tool()
def delete_grocery_list(uid: str) -> dict:
    """Delete ONE grocery list by uid (soft delete) and return it.

    Refuses to delete the current default list when no other active list is
    default: set another list's is_default first with update_grocery_list,
    then delete this one. Deleting a non-default list, or a default list that
    has another active default, is allowed. An unknown uid, or a list that was
    already deleted, returns not_found and writes nothing.

    The list's items are not deleted or moved by this call: every item keeps
    its list_uid text until edited with update_grocery_item. There is no bulk
    delete.
    """
    client = _client()
    lists = client.list_grocery_lists()
    try:
        existing = planning.find_by_uid(planning.active(lists), uid, "grocery list")
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    if existing.get("is_default"):
        other_defaults = [
            record
            for record in planning.active(lists)
            if str(record.get("uid")) != str(uid) and record.get("is_default")
        ]
        if not other_defaults:
            return {
                "error": "cannot_delete_default_list",
                "detail": (
                    f"grocery list '{uid}' is the default list and no other "
                    "active list is default; set another list's is_default "
                    "first with update_grocery_list"
                ),
                "grocery_list_uid": str(uid),
            }
    record = planning.mark_deleted(existing)
    client.save_grocery_lists([record])
    return {"result": True, "grocery_list": record}


@mcp.tool()
def create_grocery_aisle(name: str, order_flag: int | None = None) -> dict:
    """Create ONE grocery aisle and return it.

    A name that already exists (case-insensitive) creates nothing and returns
    the existing candidates. `order_flag` omitted appends after the highest
    active aisle.
    """
    client = _client()
    aisles = client.list_grocery_aisles()
    duplicates = planning.duplicate_named(aisles, name)
    if duplicates:
        return {
            "error": "duplicate_grocery_aisle_name",
            "name": name,
            "candidates": duplicates,
        }
    try:
        record = planning.create_grocery_aisle_record(
            name=name,
            order_flag=(
                planning.next_order_flag(aisles) if order_flag is None else order_flag
            ),
        )
    except ValueError as exc:
        return {"error": "invalid_grocery_aisle", "detail": str(exc)}
    client.save_grocery_aisles([record])
    return {"result": True, "grocery_aisle": record}


@mcp.tool()
def update_grocery_aisle(
    uid: str,
    name: str | None = None,
    order_flag: int | None = None,
) -> dict:
    """Edit ONE grocery aisle by uid and return the changed aisle.

    Only the supplied fields change; every other field stays as it is. A new
    name that already belongs to another active aisle returns candidates and
    changes nothing. Renaming or editing an aisle does not rewrite grocery
    items that reference it: they keep their own aisle text and aisle_uid
    until edited with update_grocery_item.

    Args:
        uid: the aisle uid from list_grocery_aisles.
        name: new aisle name (must not be empty).
        order_flag: new display order.
    """
    client = _client()
    aisles = client.list_grocery_aisles()
    try:
        existing = planning.find_by_uid(planning.active(aisles), uid, "grocery aisle")
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    if name is None and order_flag is None:
        return {
            "error": "no_changes",
            "detail": "update_grocery_aisle needs at least one field to change",
        }
    fields: dict = {}
    if name is not None:
        if not name.strip():
            return {
                "error": "invalid_grocery_aisle",
                "detail": "grocery aisle name must not be empty",
            }
        duplicates = planning.duplicate_named(aisles, name, exclude_uid=uid)
        if duplicates:
            return {
                "error": "duplicate_grocery_aisle_name",
                "name": name,
                "candidates": duplicates,
            }
        fields["name"] = name.strip()
    if order_flag is not None:
        fields["order_flag"] = order_flag
    record = planning.update_record(existing, **fields)
    client.save_grocery_aisles([record])
    return {"result": True, "grocery_aisle": record}


@mcp.tool()
def delete_grocery_aisle(uid: str) -> dict:
    """Delete ONE grocery aisle by uid (soft delete) and return it.

    Deleting an aisle does not rewrite grocery items that reference it: items
    keep their aisle and aisle_uid text until edited with update_grocery_item
    (pass a new aisle or "" to change them). This call does not touch any
    grocery item. An unknown uid, or an aisle that was already deleted,
    returns not_found and writes nothing. There is no bulk delete.
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_grocery_aisles()), uid, "grocery aisle"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    record = planning.mark_deleted(existing)
    client.save_grocery_aisles([record])
    return {"result": True, "grocery_aisle": record}


# --- category writes ---

def _category_parent(
    categories: list[dict], uid: str | None, parent_uid: str | None
) -> tuple[dict | None, dict | None]:
    """Resolve an optional parent category; refuse unknown parents and cycles."""
    if parent_uid is None or not str(parent_uid).strip():
        return None, None
    parent_text = str(parent_uid).strip()
    try:
        parent = planning.find_by_uid(
            planning.active(categories), parent_text, "category"
        )
    except ValueError:
        return None, {
            "error": "unknown_parent",
            "parent_uid": parent_text,
            "detail": f"parent category '{parent_text}' not found",
        }
    parent_record_uid = str(parent.get("uid"))
    if uid is not None and planning.parent_would_cycle(
        categories, str(uid), parent_record_uid
    ):
        return None, {
            "error": "invalid_parent",
            "parent_uid": parent_text,
            "detail": (
                "a category cannot be its own parent or one of its descendants"
            ),
        }
    return parent, None


@mcp.tool()
def create_category(
    name: str,
    parent_uid: str | None = None,
    order_flag: int | None = None,
) -> dict:
    """Create ONE recipe category and return it.

    A name that already exists among active categories (case-insensitive)
    creates nothing and returns the existing candidates. `parent_uid` omitted
    (or "") creates a top-level category; a parent that is unknown or deleted
    is refused and creates nothing. `order_flag` omitted appends after the
    highest active category.

    Recipes keep their own category references: creating, renaming or deleting
    a category here never rewrites a recipe.
    """
    client = _client()
    categories = client.list_categories()
    duplicates = planning.duplicate_named(categories, name)
    if duplicates:
        return {
            "error": "duplicate_category_name",
            "name": name,
            "candidates": duplicates,
        }
    parent, error = _category_parent(categories, None, parent_uid)
    if error is not None:
        return error
    try:
        record = planning.create_category_record(
            name=name,
            parent_uid=str(parent.get("uid")) if parent is not None else None,
            order_flag=(
                planning.next_order_flag(categories) if order_flag is None else order_flag
            ),
        )
    except ValueError as exc:
        return {"error": "invalid_category", "detail": str(exc)}
    client.save_categories([record])
    return {"result": True, "category": record}


@mcp.tool()
def update_category(
    uid: str,
    name: str | None = None,
    parent_uid: str | None = None,
    order_flag: int | None = None,
) -> dict:
    """Edit ONE recipe category by uid and return the changed category.

    Only the supplied fields change; every other field of the live record stays
    as it is. A new name that already belongs to another active category
    (case-insensitive) returns candidates and changes nothing. An empty
    `parent_uid` ("") makes the category top-level; a parent that is the
    category itself, one of its descendants, unknown or deleted is refused and
    changes nothing. `order_flag` sets the display order.

    Renaming a category does not rewrite recipe category references: recipes
    keep the category name or UID text they already carry until edited
    elsewhere (this server never writes recipes).

    Args:
        uid: the category uid from list_categories.
        name: new category name (must not be empty).
        parent_uid: new parent category uid; "" clears the parent.
        order_flag: new display order.
    """
    client = _client()
    categories = client.list_categories()
    try:
        existing = planning.find_by_uid(planning.active(categories), uid, "category")
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    if name is None and parent_uid is None and order_flag is None:
        return {
            "error": "no_changes",
            "detail": "update_category needs at least one field to change",
        }
    fields: dict = {}
    if name is not None:
        if not name.strip():
            return {
                "error": "invalid_category",
                "detail": "category name must not be empty",
            }
        duplicates = planning.duplicate_named(categories, name, exclude_uid=uid)
        if duplicates:
            return {
                "error": "duplicate_category_name",
                "name": name,
                "candidates": duplicates,
            }
        fields["name"] = name.strip()
    if parent_uid is not None:
        if not str(parent_uid).strip():
            fields["parent_uid"] = None
        else:
            parent, error = _category_parent(categories, str(uid), parent_uid)
            if error is not None:
                return error
            fields["parent_uid"] = str(parent.get("uid")) if parent is not None else None
    if order_flag is not None:
        fields["order_flag"] = order_flag
    record = planning.update_record(existing, **fields)
    client.save_categories([record])
    return {"result": True, "category": record}


@mcp.tool()
def delete_category(uid: str) -> dict:
    """Delete ONE recipe category by uid (soft delete) and return it.

    Paprika has no true DELETE endpoint for categories: the category's full
    record is re-POSTed with ``deleted: true``, which removes it from
    list_categories and from sync reads. An unknown uid, or a category that was
    already deleted, returns not_found and writes nothing.

    Deleting a category does not rewrite recipes or child categories: recipes
    keep their category references and child categories keep their parent_uid
    until edited. There is no bulk delete.
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_categories()), uid, "category"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    record = planning.mark_deleted(existing)
    client.save_categories([record])
    return {"result": True, "category": record}


# --- pantry writes ---
# The pantry write endpoint is documented upstream (`/v2/sync/pantry/`) but
# has not been live-probed on this account yet; the deploy lane synthetic-
# probes it. The record is replaced whole, so updates merge into the live
# 11-key record and a delete re-POSTs the full record with deleted: true.

@mcp.tool()
def create_pantry_item(
    ingredient: str,
    quantity: str = "",
    aisle: str = "",
    purchase_date: str | None = None,
) -> dict:
    """Create ONE pantry item and return it.

    Sends Paprika's documented pantry create subset: uid (uppercase UUID4),
    ingredient, quantity, aisle, purchase_date ("YYYY-MM-DD 00:00:00"),
    expiration_date (null) and in_stock (true). `ingredient` is the item name
    and the lower-case shopping key and must not be empty. `purchase_date` is
    a YYYY-MM-DD date; omitted uses today. The remaining live fields
    (aisle_uid, has_expiration, location_uid, notes, ...) can be set later
    with update_pantry_item, which merges into the live record.

    The pantry write endpoint is documented upstream but has not been
    live-probed on this account yet; a refused write returns the error.
    """
    try:
        record = planning.create_pantry_item_record(
            ingredient=ingredient,
            quantity=quantity,
            aisle=aisle,
            purchase_date=purchase_date,
        )
    except ValueError as exc:
        return {"error": "invalid_pantry_item", "detail": str(exc)}
    client = _client()
    client.save_pantry_items([record])
    return {"result": True, "pantry_item": record}


@mcp.tool()
def update_pantry_item(
    uid: str,
    ingredient: str | None = None,
    quantity: str | None = None,
    aisle: str | None = None,
    in_stock: bool | None = None,
    has_expiration: bool | None = None,
    expiration_date: str | None = None,
    purchase_date: str | None = None,
    location_uid: str | None = None,
    notes: str | None = None,
) -> dict:
    """Edit ONE pantry item by uid and return the changed item.

    Only the fields you pass change; every other field of the 11-key live
    record stays as it is (aisle, aisle_uid, expiration_date, has_expiration,
    in_stock, ingredient, location_uid, notes, purchase_date, quantity, uid).
    An empty string clears a text field. The date fields (purchase_date,
    expiration_date) accept YYYY-MM-DD and are stored as "YYYY-MM-DD 00:00:00";
    an empty string clears the date to "". Changing `aisle` edits the text
    only; the stored aisle_uid is left as it is.

    An unknown uid, or an item that was already deleted, returns not_found
    and writes nothing. An edit naming no field returns no_changes. There is
    no bulk update and no update by name. The pantry write endpoint is
    documented upstream but has not been live-probed on this account yet.

    Args:
        uid: the item uid from list_pantry_items.
        ingredient: new item name / shopping key (must not be empty).
        quantity: new quantity text.
        aisle: new aisle text.
        in_stock: true when the item is on hand, false when it ran out.
        has_expiration: whether the item expires.
        expiration_date: YYYY-MM-DD, or "" to clear.
        purchase_date: YYYY-MM-DD, or "" to clear.
        location_uid: new storage-location uid.
        notes: new notes text.
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_pantry_items()), uid, "pantry item"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    if (
        ingredient is None
        and quantity is None
        and aisle is None
        and in_stock is None
        and has_expiration is None
        and expiration_date is None
        and purchase_date is None
        and location_uid is None
        and notes is None
    ):
        return {
            "error": "no_changes",
            "detail": "update_pantry_item needs at least one field to change",
        }
    fields: dict = {}
    if ingredient is not None:
        if not ingredient.strip():
            return {
                "error": "invalid_pantry_item",
                "detail": "pantry ingredient must not be empty",
            }
        fields["ingredient"] = ingredient.strip()
    if quantity is not None:
        fields["quantity"] = quantity
    if aisle is not None:
        fields["aisle"] = aisle.strip()
    if in_stock is not None:
        fields["in_stock"] = in_stock
    if has_expiration is not None:
        fields["has_expiration"] = has_expiration
    for name, value in (
        ("expiration_date", expiration_date),
        ("purchase_date", purchase_date),
    ):
        if value is not None:
            text = str(value).strip()
            if text:
                try:
                    fields[name] = planning.pantry_timestamp(text)
                except ValueError as exc:
                    return {"error": "invalid_pantry_item", "detail": str(exc)}
            else:
                fields[name] = ""
    if location_uid is not None:
        fields["location_uid"] = location_uid
    if notes is not None:
        fields["notes"] = notes
    record = planning.update_record(existing, **fields)
    client.save_pantry_items([record])
    return {"result": True, "pantry_item": record}


@mcp.tool()
def delete_pantry_item(uid: str) -> dict:
    """Delete ONE pantry item by uid (soft delete) and return it.

    Paprika has no true DELETE endpoint for pantry items: the item's full
    record is re-POSTed with ``deleted: true``, which removes it from
    list_pantry_items and from sync reads. An unknown uid, or an item that was
    already deleted, returns not_found and writes nothing. There is no bulk
    delete.

    The pantry write endpoint is documented upstream but has not been
    live-probed on this account yet.
    """
    client = _client()
    try:
        existing = planning.find_by_uid(
            planning.active(client.list_pantry_items()), uid, "pantry item"
        )
    except ValueError as exc:
        return {"error": "not_found", "detail": str(exc)}
    record = planning.mark_deleted(existing)
    client.save_pantry_items([record])
    return {"result": True, "pantry_item": record}


# --- meal type writes ---

def _meal_type_target(
    types: list[dict], requested: str
) -> tuple[dict | None, dict | None]:
    """Resolve one meal type by uid, else by a unique name; never guess."""
    active_types = planning.active(types)
    available = sorted(str(t.get("name")) for t in active_types)
    text = str(requested or "").strip()
    by_uid = [t for t in active_types if text and str(t.get("uid")) == text]
    if len(by_uid) == 1:
        return by_uid[0], None
    if len(by_uid) > 1:
        return None, {
            "error": "ambiguous_meal_type",
            "requested": text,
            "candidates": planning.meal_type_candidates(by_uid),
            "available": available,
        }
    if not text:
        return None, {
            "error": "unknown_meal_type",
            "requested": text,
            "available": available,
        }
    match, candidates = planning.resolve_meal_type(active_types, text)
    if match is not None:
        return match, None
    if candidates:
        return None, {
            "error": "ambiguous_meal_type",
            "requested": text,
            "candidates": planning.meal_type_candidates(candidates),
            "available": available,
        }
    return None, {
        "error": "unknown_meal_type",
        "requested": text,
        "available": available,
    }


def _builtin_meal_type_error(target: dict) -> dict:
    name = target.get("name")
    original = target.get("original_type")
    return {
        "error": "builtin_meal_type",
        "meal_type": {
            "uid": target.get("uid"),
            "name": name,
            "original_type": original,
        },
        "detail": (
            f"'{name}' is a built-in meal type (uid {target.get('uid')}, "
            f"original_type {original}); built-in meal types cannot be edited "
            "or deleted"
        ),
    }


@mcp.tool()
def create_meal_type(
    name: str,
    color: str = "#808080",
    export_all_day: bool = False,
    export_time: int = 0,
    order_flag: int | None = None,
) -> dict:
    """Create ONE custom meal type and return it.

    A name that already exists among active meal types (case-insensitive)
    creates nothing and returns the existing candidates, because a duplicate
    name would make later meal-type lookups ambiguous. The four built-in meal
    types (fixed built-in uids) live in the account already and cannot be
    recreated here. The created custom type carries uid (uppercase UUID4),
    name, original_type null, color (hex), export_all_day (bool), export_time
    (int seconds) and order_flag; Paprika may store the created type's
    original_type as 0 after the POST; `order_flag` omitted appends after the
    highest active meal type.

    Args:
        name: display name (must not be empty).
        color: hex colour like "#4A90D9" (default "#808080").
        export_all_day: whether calendar export is an all-day event.
        export_time: export time in whole seconds (default 0).
        order_flag: optional display order; omitted uses the next free slot.
    """
    client = _client()
    types = client.list_meal_types()
    duplicates = planning.duplicate_named(types, name)
    if duplicates:
        return {
            "error": "duplicate_meal_type_name",
            "name": name,
            "candidates": duplicates,
        }
    try:
        record = planning.create_meal_type_record(
            name=name,
            color=color,
            export_all_day=export_all_day,
            export_time=export_time,
            order_flag=(
                planning.next_order_flag(types) if order_flag is None else order_flag
            ),
        )
    except ValueError as exc:
        return {"error": "invalid_meal_type", "detail": str(exc)}
    client.save_meal_types([record])
    return {"result": True, "meal_type": record}


@mcp.tool()
def update_meal_type(
    uid: str,
    name: str | None = None,
    color: str | None = None,
    export_all_day: bool | None = None,
    export_time: int | None = None,
    order_flag: int | None = None,
) -> dict:
    """Edit ONE custom meal type by uid and return the changed meal type.

    Only the supplied fields change; every other field of the live record
    stays as it is (uid, name, original_type, color, export_all_day,
    export_time, order_flag). Built-in meal types (identified by their fixed
    built-in uids) cannot be edited: the call returns builtin_meal_type and
    writes nothing; custom types with original_type 0 or null are editable.
    `uid`
    may also be a name that matches exactly one active meal type
    (case-insensitive, unique prefix accepted); an unknown type returns
    unknown_meal_type with available names and an ambiguous one returns
    ambiguous_meal_type with candidates and available names, both writing
    nothing. A new name that duplicates another active meal type returns
    duplicate_meal_type_name with candidates and changes nothing.

    Args:
        uid: the meal-type uid from list_meal_types (or a unique name).
        name: new name (must not be empty).
        color: new hex colour like "#4A90D9".
        export_all_day: whether calendar export is an all-day event.
        export_time: export time in whole seconds (non-negative).
        order_flag: new display order.
    """
    client = _client()
    types = client.list_meal_types()
    target, error = _meal_type_target(types, uid)
    if error is not None:
        return error
    if planning.is_builtin_meal_type(target):
        return _builtin_meal_type_error(target)
    if (
        name is None
        and color is None
        and export_all_day is None
        and export_time is None
        and order_flag is None
    ):
        return {
            "error": "no_changes",
            "detail": "update_meal_type needs at least one field to change",
        }
    fields: dict = {}
    if name is not None:
        if not name.strip():
            return {
                "error": "invalid_meal_type",
                "detail": "meal type name must not be empty",
            }
        duplicates = planning.duplicate_named(
            types, name, exclude_uid=str(target.get("uid"))
        )
        if duplicates:
            return {
                "error": "duplicate_meal_type_name",
                "name": name,
                "candidates": duplicates,
            }
        fields["name"] = name.strip()
    if color is not None:
        try:
            fields["color"] = planning.normalize_meal_type_color(color)
        except ValueError as exc:
            return {"error": "invalid_meal_type", "detail": str(exc)}
    if export_all_day is not None:
        if not isinstance(export_all_day, bool):
            return {
                "error": "invalid_meal_type",
                "detail": "export_all_day must be true or false",
            }
        fields["export_all_day"] = export_all_day
    if export_time is not None:
        if (
            isinstance(export_time, bool)
            or not isinstance(export_time, int)
            or export_time < 0
        ):
            return {
                "error": "invalid_meal_type",
                "detail": (
                    "export_time must be a non-negative whole number of seconds"
                ),
            }
        fields["export_time"] = export_time
    if order_flag is not None:
        fields["order_flag"] = order_flag
    record = planning.update_record(target, **fields)
    client.save_meal_types([record])
    return {"result": True, "meal_type": record}


@mcp.tool()
def delete_meal_type(uid: str) -> dict:
    """Delete ONE custom meal type by uid (soft delete) and return it.

    Built-in meal types (identified by their fixed built-in uids) cannot be
    deleted: the call returns builtin_meal_type and writes nothing; custom
    types with original_type 0 or null can be deleted. A custom type's full
    record is re-POSTed with ``deleted: true``. An unknown type returns
    unknown_meal_type with available names; an ambiguous name returns
    ambiguous_meal_type with candidates and available names; both write
    nothing.

    Deleting a meal type does not rewrite meal-plan entries or saved-menu
    items that reference its type_uid: those records keep their type_uid text
    until edited. There is no bulk delete.
    """
    client = _client()
    types = client.list_meal_types()
    target, error = _meal_type_target(types, uid)
    if error is not None:
        return error
    if planning.is_builtin_meal_type(target):
        return _builtin_meal_type_error(target)
    record = planning.mark_deleted(target)
    client.save_meal_types([record])
    return {"result": True, "meal_type": record}


# --- recipe writes ---
# Paprika writes a recipe whole to POST /v2/sync/recipe/<uid>/ (one gzipped
# object, not an array). Creates build every documented field with defaults;
# updates merge into the live record fetched from get_recipe so iOS/server
# extras (servings_min/max, prep/cook/total_minutes, cookbook_uid,
# metadata_version, photo fields, photo_url, created, on_grocery_list,
# in_trash, ...) survive. Every successful write recomputes the change-detection
# hash and invalidates the recipe index for that uid so search and summaries
# never serve a stale version. Recipe content is never logged or written
# anywhere by this server.

def _recipe_for_edit(
    client: PaprikaClient, uid: str
) -> tuple[dict | None, dict | None]:
    """Fetch one full live recipe for editing; unknown uid returns not_found."""
    uid_text = str(uid or "").strip()
    if not uid_text:
        return None, {
            "error": "not_found",
            "detail": f"recipe '{uid_text}' not found",
        }
    try:
        recipe = client.get_recipe(uid_text)
    except Exception as exc:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        if isinstance(exc, KeyError) or status == 404:
            return None, {
                "error": "not_found",
                "detail": f"recipe '{uid_text}' not found",
            }
        return None, {
            "error": "recipe_lookup_failed",
            "recipe_uid": uid_text,
            "detail": type(exc).__name__,
        }
    if not isinstance(recipe, dict) or not recipe:
        return None, {
            "error": "not_found",
            "detail": f"recipe '{uid_text}' not found",
        }
    if not str(recipe.get("uid") or "").strip():
        return None, {
            "error": "recipe_lookup_failed",
            "recipe_uid": uid_text,
            "detail": "live recipe is missing its uid",
        }
    return recipe, None


def _resolved_recipe_categories(
    client: PaprikaClient,
    categories: list[str],
    existing: list[object] | None = None,
) -> tuple[list[str] | None, dict | None]:
    try:
        account_categories = client.list_categories()
        return (
            planning.resolve_recipe_categories(
                categories, account_categories, existing=existing
            ),
            None,
        )
    except ValueError as exc:
        return None, {"error": "invalid_recipe", "detail": str(exc)}


@mcp.tool()
def create_recipe(
    name: str,
    ingredients: str = "",
    directions: str = "",
    description: str = "",
    notes: str = "",
    nutritional_info: str = "",
    servings: str = "",
    difficulty: str = "",
    prep_time: str = "",
    cook_time: str = "",
    total_time: str = "",
    rating: int = 0,
    categories: list[str] | None = None,
    source: str = "",
    source_url: str = "",
    image_url: str = "",
    on_favorites: bool = False,
    is_pinned: bool = False,
    scale: str | None = None,
) -> dict:
    """Create ONE recipe and return the complete created record.

    Sends one full recipe object (the per-uid endpoint replaces the whole
    record) with an uppercase UUID4 uid, Paprika's documented defaults for
    unused text (""), rating 0, categories [], booleans false, photo fields
    empty/null, photo_url null, on_grocery_list null, in_trash false, the
    current timestamp for created, and a fresh 64-char lowercase hex hash.

    `categories` is a list of category names or UIDs; known values resolve to
    the account's category UIDs (Paprika 4's live shape) and unknown values are
    stored as given. `scale=""` is stored as null. A blank name, non-text
    field, rating outside 0-5 or non-bool flag returns invalid_recipe and
    writes nothing. There is no photo upload or delete tool and no bulk create.

    On success the recipe index is invalidated for the new uid so search and
    summaries refresh in the background; the server never logs recipe content.
    """
    client = _client()
    resolved_categories: list[str] = []
    if categories is not None and categories:
        resolved, error = _resolved_recipe_categories(client, categories)
        if error is not None:
            return error
        resolved_categories = resolved or []
    try:
        record = planning.create_recipe_record(
            name=name,
            ingredients=ingredients,
            directions=directions,
            description=description,
            notes=notes,
            nutritional_info=nutritional_info,
            servings=servings,
            difficulty=difficulty,
            prep_time=prep_time,
            cook_time=cook_time,
            total_time=total_time,
            rating=rating,
            categories=resolved_categories if categories is not None else [],
            source=source,
            source_url=source_url,
            image_url=image_url,
            on_favorites=on_favorites,
            is_pinned=is_pinned,
            scale=scale,
        )
    except ValueError as exc:
        return {"error": "invalid_recipe", "detail": str(exc)}
    client.save_recipe(record)
    _recipe_index.invalidate(str(record["uid"]))
    return {"result": True, "recipe": record}


@mcp.tool()
def update_recipe(
    uid: str,
    name: str | None = None,
    ingredients: str | None = None,
    directions: str | None = None,
    description: str | None = None,
    notes: str | None = None,
    nutritional_info: str | None = None,
    servings: str | None = None,
    difficulty: str | None = None,
    prep_time: str | None = None,
    cook_time: str | None = None,
    total_time: str | None = None,
    rating: int | None = None,
    categories: list[str] | None = None,
    source: str | None = None,
    source_url: str | None = None,
    image_url: str | None = None,
    on_favorites: bool | None = None,
    is_pinned: bool | None = None,
    scale: str | None = None,
) -> dict:
    """Edit ONE recipe by uid and return the complete changed recipe.

    Fetches the full live recipe, merges only the supplied fields, and POSTs
    the whole merged object, so every unpassed field survives — including iOS
    and server extras (servings_min/max, prep/cook/total_minutes,
    cookbook_uid, metadata_version, photo fields, photo_url, created,
    on_grocery_list, in_trash). The change-detection `hash` is always replaced
    with a fresh 64-char lowercase hex value. An empty string clears a text
    field; `scale=""` clears the scale to null; `categories` replaces the list
    while preserving the live record's shape: if the live categories use
    category UIDs (Paprika 4), known names resolve to UIDs; if the live list
    uses names (older records), known UIDs resolve to names; unknown values
    pass through as given.

    An unknown uid returns not_found and writes nothing; naming no field
    returns no_changes; a blank name, wrong type, rating outside 0-5 or
    non-bool flag returns invalid_recipe and writes nothing. Recipe photos
    and permanent delete have no tools here. On success the recipe index is
    invalidated for this uid so search and summaries are never stale, and the
    server never logs recipe content.
    """
    fields = (
        name,
        ingredients,
        directions,
        description,
        notes,
        nutritional_info,
        servings,
        difficulty,
        prep_time,
        cook_time,
        total_time,
        rating,
        categories,
        source,
        source_url,
        image_url,
        on_favorites,
        is_pinned,
        scale,
    )
    if all(value is None for value in fields):
        return {
            "error": "no_changes",
            "detail": "update_recipe needs at least one field to change",
        }
    client = _client()
    existing, error = _recipe_for_edit(client, uid)
    if error is not None:
        return error
    resolved_categories: list[str] | None = None
    if categories is not None:
        live_categories = existing.get("categories")
        resolved, error = _resolved_recipe_categories(
            client,
            categories,
            existing=live_categories if isinstance(live_categories, list) else None,
        )
        if error is not None:
            return error
        resolved_categories = resolved
    try:
        record = planning.update_recipe_record(
            existing,
            name=name,
            ingredients=ingredients,
            directions=directions,
            description=description,
            notes=notes,
            nutritional_info=nutritional_info,
            servings=servings,
            difficulty=difficulty,
            prep_time=prep_time,
            cook_time=cook_time,
            total_time=total_time,
            rating=rating,
            categories=resolved_categories,
            source=source,
            source_url=source_url,
            image_url=image_url,
            on_favorites=on_favorites,
            is_pinned=is_pinned,
            scale=scale,
        )
    except ValueError as exc:
        return {"error": "invalid_recipe", "detail": str(exc)}
    client.save_recipe(record)
    _recipe_index.invalidate(str(record.get("uid") or uid))
    return {"result": True, "recipe": record}


@mcp.tool()
def delete_recipe(uid: str) -> dict:
    """Soft-delete ONE recipe by uid (move it to Paprika's trash) and return it.

    Paprika has no true DELETE endpoint and permanent delete is not exposed
    here: the full live recipe is re-POSTed with `in_trash: true` and a fresh
    64-char hex change-detection `hash`, every other field preserved. The
    recipe index is invalidated for this uid immediately, so the trashed
    recipe is hidden from search_recipes and list_recipes_summary at once and
    the background worker refetches it as trashed. Restore it with
    restore_recipe(uid). There is no bulk delete: this takes one explicit uid.

    An unknown uid returns not_found; a recipe already in trash returns
    already_in_trash; both write nothing. The server never logs recipe content.
    """
    client = _client()
    existing, error = _recipe_for_edit(client, uid)
    if error is not None:
        return error
    record_uid = str(existing.get("uid"))
    if existing.get("in_trash") is True:
        return {
            "error": "already_in_trash",
            "recipe_uid": record_uid,
            "detail": f"recipe '{record_uid}' is already in trash",
        }
    record = planning.set_recipe_trash(existing, trashed=True)
    client.save_recipe(record)
    _recipe_index.invalidate(record_uid)
    return {"result": True, "recipe": record}


@mcp.tool()
def restore_recipe(uid: str) -> dict:
    """Restore ONE trashed recipe by uid (set in_trash false) and return it.

    Takes the full live (trashed) recipe, sets `in_trash: false`, replaces the
    change-detection `hash` with a fresh 64-char hex value, preserves every
    other field, and re-POSTs the whole record to the per-uid endpoint. The
    recipe index is invalidated for this uid, so the background worker
    refetches it as active and search_recipes / list_recipes_summary show it
    again. One explicit uid only; the server never logs recipe content.

    An unknown uid returns not_found; a recipe that is not in trash returns
    not_in_trash; both write nothing.
    """
    client = _client()
    existing, error = _recipe_for_edit(client, uid)
    if error is not None:
        return error
    record_uid = str(existing.get("uid"))
    if existing.get("in_trash") is not True:
        return {
            "error": "not_in_trash",
            "recipe_uid": record_uid,
            "detail": f"recipe '{record_uid}' is not in trash",
        }
    record = planning.set_recipe_trash(existing, trashed=False)
    client.save_recipe(record)
    _recipe_index.invalidate(record_uid)
    return {"result": True, "recipe": record}


# --- read-only plan brief ---

def _plan_recipe_entry(
    recipe_uid: str | None,
    recipes_by_uid: dict,
    pantry_items: list[dict],
) -> tuple[str, dict | None]:
    """Shape one meal's linked recipe: summary, annotated lines, status."""
    uid = str(recipe_uid or "").strip()
    if not uid:
        return "no_recipe", None
    brief = recipes_by_uid.get(uid)
    if brief is None:
        return "not_indexed", None
    if brief.get("in_trash"):
        return "trashed", None
    lines = planning.annotate_ingredient_lines(
        brief.get("ingredients") or [], pantry_items
    )
    matched = sum(1 for line in lines if line["matched"])
    recipe = {
        "summary": {
            "uid": brief.get("uid"),
            "name": brief.get("name"),
            "categories": brief.get("categories") or [],
            "rating": brief.get("rating"),
            "total_time": brief.get("total_time"),
            "servings": brief.get("servings"),
            "difficulty": brief.get("difficulty"),
            "source": brief.get("source"),
            "hash": brief.get("hash"),
        },
        "ingredient_lines": lines,
        "ingredient_count": len(lines),
        "matched_ingredient_count": matched,
        "unmatched_ingredient_count": len(lines) - matched,
    }
    return "ok", recipe


@mcp.tool()
def get_plan_brief(start_date: str, end_date: str) -> dict:
    """Read-only meal-plan brief over a date range, with recipes and pantry matches.

    One composite read that bundles the current plan with each linked recipe's
    summary and ingredient lines and flags which ingredients are already in
    the pantry. It is read-only and writes nothing.

    Dates are inclusive and must be YYYY-MM-DD; an invalid date returns
    invalid_date and a start after end returns invalid_date_range, both without
    any Paprika read. Soft-deleted meal-plan entries are excluded (as in
    list_meal_plans), and each meal entry carries its `meal_type_name`.

    Linked recipes come from the warm recipe index, not one get_recipe call per
    meal: `recipe_status` is "ok" (with `summary`, `ingredient_lines` and the
    matched/unmatched counts), "no_recipe" for a text-only entry, "trashed" for
    a trashed recipe, or "not_indexed" when the index does not hold that uid
    yet (the `index` block's note says why the answer may be incomplete).
    `index` carries the recipe index freshness: indexed, pending, failed,
    complete, note, index_source, refreshed_at, snapshot_recipes and snapshot.

    Pantry matching is advisory and deterministic: an ingredient line is
    matched when an in-stock pantry item's normalized ingredient phrase (case-
    insensitive, whole-word, punctuation collapsed to spaces) appears inside
    the normalized line. Every ingredient line is listed either with `matched`
    true and its `pantry_matches`, or explicitly `matched` false with an empty
    list; no line is dropped. Out-of-stock items never match.

    Args:
        start_date: inclusive first day (YYYY-MM-DD).
        end_date: inclusive last day (YYYY-MM-DD).
    """
    try:
        start = planning.parse_date(start_date)
        end = planning.parse_date(end_date)
    except ValueError as exc:
        return {"error": "invalid_date", "detail": str(exc)}
    if start > end:
        return {
            "error": "invalid_date_range",
            "detail": (
                f"start_date {start.isoformat()} is after "
                f"end_date {end.isoformat()}"
            ),
        }
    client = _client()
    meals = planning.active(client.list_meal_plans())
    names_by_uid = planning.meal_type_names(client.list_meal_types())
    pantry_items = [
        item
        for item in planning.active(client.list_pantry_items())
        if item.get("in_stock", True)
    ]
    in_range: list[dict] = []
    for meal in meals:
        meal_date_str = str(meal.get("date", "")).split(" ")[0]
        try:
            meal_date = planning.parse_date(meal_date_str)
        except ValueError:
            continue
        if start <= meal_date <= end:
            in_range.append(meal)
    in_range.sort(
        key=lambda meal: (
            str(meal.get("date", "")),
            meal.get("order_flag")
            if isinstance(meal.get("order_flag"), int)
            and not isinstance(meal.get("order_flag"), bool)
            else 0,
            str(meal.get("name") or ""),
            str(meal.get("uid") or ""),
        )
    )
    recipe_uids = [
        str(meal.get("recipe_uid") or "").strip() for meal in in_range
    ]
    index_result = _recipe_index.plan_recipes(recipe_uids)
    recipes_by_uid = index_result["recipes"]
    entries: list[dict] = []
    for meal in in_range:
        entry = dict(meal)
        entry["meal_type_name"] = planning.meal_type_label(meal, names_by_uid)
        status, recipe = _plan_recipe_entry(
            meal.get("recipe_uid"), recipes_by_uid, pantry_items
        )
        entry["recipe_status"] = status
        entry["recipe"] = recipe
        entries.append(entry)
    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "count": len(entries),
        "meals": entries,
        "pantry": {
            "in_stock_items": len(pantry_items),
            "matching": "advisory whole-word phrase match on normalized text",
        },
        "index": index_result["index"],
    }


def main() -> None:
    settings = get_settings()
    mcp.run(transport="http", host="127.0.0.1", port=settings.paprika_port)


if __name__ == "__main__":
    main()
