"""Pure helpers for meal-plan, saved-menu and grocery-item writes.

Paprika's sync API has no per-uid write endpoint for these resources. A
create or update is a gzip-compressed JSON array POSTed to the collection
(``/v2/sync/meals/``, ``/v2/sync/menus/``, ``/v2/sync/menuitems/``,
``/v2/sync/groceries/``), and a delete is the same full record with
``deleted: true``. The API replaces the whole record, so an update must start
from the current record and preserve fields the caller did not change.

This module holds the record-shaping logic with no I/O, so it is testable
with synthetic fixtures. The server layer does the lookups and the POSTs.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date as Date
from datetime import datetime
from uuid import uuid4

MEAL_TYPES = {0: "Breakfast", 1: "Lunch", 2: "Dinner", 3: "Snack"}
BUILTIN_MEAL_TYPE_ORIGINALS = (0, 1, 2, 3)
# The four built-in meal types are identified by their fixed uids, not by
# original_type: Paprika accepts a posted custom type's original_type null
# and stores it as 0, so original_type 0 cannot distinguish a custom type
# from Breakfast. Each built-in uid is the uppercase SHA-256 hex digest of
# its standard name (Breakfast, Lunch, Dinner, Snacks), verified against the
# live account's built-in records.
BUILTIN_MEAL_TYPE_UIDS = frozenset({
    "913D33C7FD39DB8C8C4514669B011F617D911345592CC77B309B812667959720",
    "74B7DE10D8791D7B501CB5DC41365994F2CC80227B7CE5CB2548E24AF26DC939",
    "216713D08860CFA0D9787EA5C6CEBC8A8F5B73777F91C904853AC234BB9DF642",
    "CAE5ADDAAB3EAE7D474EC14086EB0429CAE123F3E5865BDF4879183A7D444BE1",
})
_HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
UNSET = object()


def new_uid() -> str:
    return str(uuid4()).upper()


def parse_date(value: str) -> Date:
    """Parse YYYY-MM-DD (the time part of an existing value is ignored)."""
    try:
        return Date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        raise ValueError(f"'{value}' is not a date; use YYYY-MM-DD.") from None


def active(records: list[dict]) -> list[dict]:
    """Drop soft-deleted records (Paprika omits the key when false)."""
    return [record for record in records if not record.get("deleted")]


def find_by_uid(records: list[dict], uid: str, kind: str) -> dict:
    """Return exactly one record by uid or raise; never guess."""
    matches = [r for r in records if str(r.get("uid")) == str(uid)]
    if not matches:
        raise ValueError(f"{kind} '{uid}' not found")
    if len(matches) > 1:
        raise ValueError(f"{kind} '{uid}' is ambiguous ({len(matches)} records)")
    return matches[0]


def resolve_meal_type(types: list[dict], name: str | None) -> tuple[dict | None, list[dict]]:
    """Resolve a meal-type name to one record.

    Returns ``(record, [])`` on a unique match. Returns ``(None, candidates)``
    when more than one record matches (the caller must not guess), or
    ``(None, [])`` when nothing matches. Exact case-insensitive names win;
    otherwise a unique prefix match is accepted ("snack" -> "Snacks").
    """
    available = active(types)
    wanted = (name or "Dinner").strip().casefold()

    def type_name(record: dict) -> str:
        return str(record.get("name", "")).strip().casefold()

    exact = [t for t in available if type_name(t) == wanted]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, exact
    prefix = [
        t
        for t in available
        if type_name(t).startswith(wanted) or wanted.startswith(type_name(t))
    ]
    if len(prefix) == 1:
        return prefix[0], []
    if len(prefix) > 1:
        return None, prefix
    return None, []


def meal_type_number(meal_type: dict) -> int:
    """The numeric `type` for a meal-type record (0 for custom types)."""
    original = meal_type.get("original_type")
    return original if isinstance(original, int) else 0


def meal_type_names(types: list[dict]) -> dict[str, str]:
    """uid -> name for every meal type the account defines."""
    return {
        str(t.get("uid")): str(t.get("name"))
        for t in types
        if t.get("uid") and t.get("name")
    }


def meal_type_label(meal: dict, names_by_uid: dict[str, str]) -> str:
    """The name of a meal entry's meal type.

    The app keys an entry on ``type_uid``. The numeric ``type`` cannot tell
    custom types apart, because every custom type shares 0 with Breakfast, so
    the label is the account's own name for the entry's ``type_uid``. The
    numeric map is used only when ``type_uid`` is empty or unknown.
    """
    type_uid = str(meal.get("type_uid") or "")
    if type_uid and type_uid in names_by_uid:
        return names_by_uid[type_uid]
    return MEAL_TYPES.get(meal.get("type"), "Unknown")


def is_builtin_meal_type(record: dict) -> bool:
    """True for the four built-in meal types, identified by their fixed uid.

    Built-ins are named by the app and cannot be edited or deleted here.
    ``original_type`` alone is not a discriminator: Paprika stores a custom
    type's ``original_type`` as null or normalizes it to 0, so a custom type
    with ``original_type`` 0 or None is editable and deletable. The fixed
    built-in uids are the discriminator.
    """
    uid = record.get("uid")
    return isinstance(uid, str) and uid.strip().upper() in BUILTIN_MEAL_TYPE_UIDS


def normalize_meal_type_color(color: str) -> str:
    """Validate a hex colour like #4A90D9 and return it uppercase."""
    text = str(color).strip()
    if not _HEX_COLOR.fullmatch(text):
        raise ValueError("color must be a hex colour like #4A90D9")
    return text.upper()


def create_meal_type_record(
    *,
    name: str,
    color: str = "#808080",
    export_all_day: bool = False,
    export_time: int = 0,
    order_flag: int = 0,
) -> dict:
    """Build a new custom meal-type record.

    Custom types carry uid, name, original_type (None), color (hex),
    export_all_day (bool), export_time (int seconds) and order_flag. The four
    built-in types have fixed built-in uids and are never built here. Paprika
    may store the posted original_type null of a new custom type as 0.
    """
    if not name.strip():
        raise ValueError("meal type name must not be empty")
    if not isinstance(export_all_day, bool):
        raise ValueError("export_all_day must be true or false")
    if (
        isinstance(export_time, bool)
        or not isinstance(export_time, int)
        or export_time < 0
    ):
        raise ValueError("export_time must be a non-negative whole number of seconds")
    return {
        "uid": new_uid(),
        "name": name.strip(),
        "original_type": None,
        "color": normalize_meal_type_color(color),
        "export_all_day": export_all_day,
        "export_time": export_time,
        "order_flag": order_flag,
    }


def meal_type_candidates(types: list[dict]) -> list[dict]:
    """Compact candidate view for an ambiguous meal-type error."""
    return [
        {"uid": t.get("uid"), "name": t.get("name")}
        for t in types
    ]


def create_meal_record(
    *,
    date: str,
    meal_type: dict,
    name: str,
    recipe_uid: str | None = None,
    order_flag: int = 0,
) -> dict:
    day = parse_date(date)
    return {
        "uid": new_uid(),
        "recipe_uid": recipe_uid,
        "date": f"{day.isoformat()} 00:00:00",
        "type": meal_type_number(meal_type),
        "name": name,
        "order_flag": order_flag,
        "type_uid": str(meal_type.get("uid") or ""),
        "scale": None,
        "is_ingredient": False,
        "deleted": False,
    }


def update_meal_record(
    existing: dict,
    *,
    date: str | None = None,
    meal_type: dict | None = None,
    name: str | None = None,
    recipe_uid: object = UNSET,
    order_flag: int | None = None,
    scale: str | None = None,
    is_ingredient: bool | None = None,
) -> dict:
    """Return a full replacement record with only the requested changes.

    Live meal entries carry ``scale`` (null or a serving scale) and
    ``is_ingredient`` (bool) as well as the date, type, name, recipe link and
    order_flag. Unpassed keys survive; ``scale=""`` clears the scale to null
    and ``is_ingredient`` must be true or false.
    """
    record = dict(existing)
    if date is not None:
        record["date"] = f"{parse_date(date).isoformat()} 00:00:00"
    if meal_type is not None:
        record["type"] = meal_type_number(meal_type)
        record["type_uid"] = str(meal_type.get("uid") or "")
    if recipe_uid is not UNSET:
        record["recipe_uid"] = recipe_uid
    if name is not None:
        record["name"] = name
    if order_flag is not None:
        record["order_flag"] = order_flag
    if scale is not None:
        record["scale"] = scale if str(scale).strip() else None
    if is_ingredient is not None:
        if not isinstance(is_ingredient, bool):
            raise ValueError("is_ingredient must be true or false")
        record["is_ingredient"] = is_ingredient
    record["deleted"] = False
    return record


def create_menu_record(
    *,
    name: str,
    days: int,
    notes: str = "",
    order_flag: int = 0,
) -> dict:
    if not name.strip():
        raise ValueError("menu name must not be empty")
    if days < 1:
        raise ValueError("days must be at least 1")
    return {
        "uid": new_uid(),
        "name": name.strip(),
        "notes": notes,
        "days": days,
        "order_flag": order_flag,
        "deleted": False,
    }


def rename_menu_record(existing: dict, name: str) -> dict:
    if not name.strip():
        raise ValueError("menu name must not be empty")
    record = dict(existing)
    record["name"] = name.strip()
    record["deleted"] = False
    return record


def highest_menu_item_day(items: list[dict], menu_uid: str) -> int:
    """The highest active item day in one menu (0 when the menu has no items).

    Soft-deleted items and items of other menus are ignored, and non-integer
    day values are not counted: only a real active item can block shortening
    the menu.
    """
    days = [
        item.get("day")
        for item in active(items)
        if str(item.get("menu_uid")) == str(menu_uid)
        and isinstance(item.get("day"), int)
        and not isinstance(item.get("day"), bool)
    ]
    return max(days, default=0)


def update_menu_record(
    existing: dict,
    *,
    days: int | None = None,
    notes: str | None = None,
    order_flag: int | None = None,
    highest_item_day: int | None = None,
) -> dict:
    """Return a full replacement menu record with only the requested changes.

    ``days`` may not shrink below an active item's day: a menu shorter than
    one of its items would orphan that item on a day the menu no longer has.
    The error names the blocking day so the caller can move or remove the item
    first. The live record's other keys (uid, name, deleted, ...) survive.
    """
    fields: dict = {}
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, int):
            raise ValueError("days must be a whole number")
        if days < 1:
            raise ValueError("days must be at least 1")
        if highest_item_day is not None and days < highest_item_day:
            raise ValueError(
                f"menu has an active item on day {highest_item_day}; "
                f"days cannot be less than {highest_item_day}"
            )
        fields["days"] = days
    if notes is not None:
        fields["notes"] = notes
    if order_flag is not None:
        if isinstance(order_flag, bool) or not isinstance(order_flag, int):
            raise ValueError("order_flag must be a whole number")
        fields["order_flag"] = order_flag
    return update_record(existing, **fields)


def create_menu_item_record(
    *,
    menu_uid: str,
    name: str,
    day: int,
    recipe_uid: str | None = None,
    order_flag: int = 0,
    type_uid: str = "",
    scale: str | None = None,
    is_ingredient: bool = False,
    menu_days: int | None = None,
) -> dict:
    if not name.strip():
        raise ValueError("menu item name must not be empty")
    if day < 1:
        raise ValueError("day must be at least 1")
    if menu_days is not None and day > menu_days:
        raise ValueError(
            f"day {day} is past the end of this menu, which has {menu_days} days"
        )
    return {
        "uid": new_uid(),
        "menu_uid": menu_uid,
        "recipe_uid": recipe_uid,
        "name": name.strip(),
        "day": day,
        "order_flag": order_flag,
        "type_uid": type_uid,
        "scale": scale,
        "is_ingredient": is_ingredient,
        "deleted": False,
    }


def update_menu_item_record(
    existing: dict,
    *,
    name: str | None = None,
    day: int | None = None,
    order_flag: int | None = None,
    recipe_uid: object = UNSET,
    type_uid: str | None = None,
    scale: str | None = None,
    is_ingredient: bool | None = None,
    menu_uid: str | None = None,
    menu_days: int | None = None,
) -> dict:
    """Return a full replacement menu-item record with only the requested changes.

    Every key of the live record survives except the named fields. ``day`` and
    a move to ``menu_uid`` are checked against ``menu_days`` (the target menu's
    length) when given; moving without a new day still has to fit the target.
    ``scale=""`` clears the scale to null. The ``deleted`` key is neither added
    nor removed: this is an edit, not a delete.
    """
    fields: dict = {}
    if name is not None:
        if not name.strip():
            raise ValueError("menu item name must not be empty")
        fields["name"] = name.strip()
    if day is not None:
        if isinstance(day, bool) or not isinstance(day, int):
            raise ValueError("day must be a whole number")
        if day < 1:
            raise ValueError("day must be at least 1")
        fields["day"] = day
    effective_day = fields.get("day", existing.get("day"))
    if menu_days is not None and (
        isinstance(effective_day, bool)
        or not isinstance(effective_day, int)
        or effective_day < 1
    ):
        raise ValueError(f"day {effective_day!r} is not a valid day in the target menu")
    if (
        menu_days is not None
        and isinstance(effective_day, int)
        and not isinstance(effective_day, bool)
        and effective_day > menu_days
    ):
        raise ValueError(
            f"day {effective_day} is past the end of this menu, which has "
            f"{menu_days} days"
        )
    if order_flag is not None:
        if isinstance(order_flag, bool) or not isinstance(order_flag, int):
            raise ValueError("order_flag must be a whole number")
        fields["order_flag"] = order_flag
    if recipe_uid is not UNSET:
        if recipe_uid is not None and not str(recipe_uid).strip():
            raise ValueError("recipe_uid must not be empty; pass null to clear")
        fields["recipe_uid"] = recipe_uid
    if type_uid is not None:
        fields["type_uid"] = type_uid
    if scale is not None:
        fields["scale"] = scale if str(scale).strip() else None
    if is_ingredient is not None:
        if not isinstance(is_ingredient, bool):
            raise ValueError("is_ingredient must be true or false")
        fields["is_ingredient"] = is_ingredient
    if menu_uid is not None:
        if not str(menu_uid).strip():
            raise ValueError("menu_uid must not be empty")
        fields["menu_uid"] = str(menu_uid)
    return update_record(existing, **fields)


def items_of_active_menus(items: list[dict], menus: list[dict]) -> list[dict]:
    """Active items whose menu is active too, so a deleted menu leaves no
    ghost items in a listing."""
    live = {str(menu.get("uid")) for menu in active(menus)}
    return [
        item for item in active(items) if str(item.get("menu_uid")) in live
    ]


def new_recipe_hash() -> str:
    """A fresh 64-char lowercase hex change-detection hash for one recipe write.

    Paprika documents the recipe ``hash`` as SHA256(UUID4) by default and the
    API reference states that any 64-char hex string is accepted and the hash
    must simply change whenever recipe content changes. This is that default:
    a fresh SHA256 of a random UUID4, never reused across writes.
    """
    return hashlib.sha256(str(uuid4()).encode("utf-8")).hexdigest()


def _recipe_text(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    return value


def _recipe_bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be true or false")
    return value


def _recipe_rating(value: object) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 0 <= value <= 5
    ):
        raise ValueError("rating must be a whole number from 0 to 5")
    return value


def _recipe_categories(value: object) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ValueError("categories must be a list of non-empty category names or UIDs")
    return list(value)


def _recipe_scale(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("scale must be text or null")
    return value if value.strip() else None


def create_recipe_record(
    *,
    uid: str | None = None,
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
    created: str | None = None,
    recipe_hash: str | None = None,
) -> dict:
    """Build a complete new recipe record with Paprika's documented defaults.

    The per-uid endpoint replaces the whole recipe, so a create sends every
    documented field: a caller-supplied name and fields, empty strings for
    unused text, rating 0, categories [], booleans false, photo fields empty
    or null, a fresh uppercase UUID4 uid, the current timestamp for created
    and a fresh 64-char hex hash. The server owns photo uploads and permanent
    delete, so no photo or deleted field is built here.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("recipe name must not be empty")
    text_fields = {
        "ingredients": ingredients,
        "directions": directions,
        "description": description,
        "notes": notes,
        "nutritional_info": nutritional_info,
        "servings": servings,
        "difficulty": difficulty,
        "prep_time": prep_time,
        "cook_time": cook_time,
        "total_time": total_time,
        "source": source,
        "source_url": source_url,
        "image_url": image_url,
    }
    for field, value in text_fields.items():
        _recipe_text(value, field)
    validated = {
        "rating": _recipe_rating(rating),
        "categories": _recipe_categories([] if categories is None else categories),
        "on_favorites": _recipe_bool(on_favorites, "on_favorites"),
        "is_pinned": _recipe_bool(is_pinned, "is_pinned"),
        "scale": _recipe_scale(scale),
    }
    if created is None:
        created = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    else:
        _recipe_text(created, "created")
    record_uid = new_uid() if uid is None else str(uid).strip()
    if not record_uid:
        raise ValueError("recipe uid must not be empty")
    return {
        "uid": record_uid,
        "name": name.strip(),
        "ingredients": text_fields["ingredients"],
        "directions": text_fields["directions"],
        "description": text_fields["description"],
        "notes": text_fields["notes"],
        "nutritional_info": text_fields["nutritional_info"],
        "servings": text_fields["servings"],
        "difficulty": text_fields["difficulty"],
        "prep_time": text_fields["prep_time"],
        "cook_time": text_fields["cook_time"],
        "total_time": text_fields["total_time"],
        "rating": validated["rating"],
        "categories": validated["categories"],
        "source": text_fields["source"],
        "source_url": text_fields["source_url"],
        "image_url": text_fields["image_url"],
        "photo": "",
        "photo_hash": "",
        "photo_large": None,
        "photo_url": None,
        "hash": new_recipe_hash() if recipe_hash is None else recipe_hash,
        "created": created,
        "on_favorites": validated["on_favorites"],
        "on_grocery_list": None,
        "in_trash": False,
        "is_pinned": validated["is_pinned"],
        "scale": validated["scale"],
    }


def update_recipe_record(
    existing: dict,
    *,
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
    """Return a full replacement recipe with only the supplied fields changed.

    Paprika replaces the whole recipe on every write, so the edit starts from
    the full live record and keeps every key the caller did not name: iOS and
    server extras such as servings_min/max, prep/cook/total_minutes,
    cookbook_uid, metadata_version, photo fields, photo_url, created,
    on_grocery_list and in_trash survive the merge. The change-detection
    ``hash`` is always replaced with a fresh 64-char hex value. ``scale=""``
    clears the scale to null. ``categories`` is written as given (the server
    resolves names against the account's categories before calling this).
    """
    record = dict(existing)
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("recipe name must not be empty")
        record["name"] = name.strip()
    text_fields = (
        ("ingredients", ingredients),
        ("directions", directions),
        ("description", description),
        ("notes", notes),
        ("nutritional_info", nutritional_info),
        ("servings", servings),
        ("difficulty", difficulty),
        ("prep_time", prep_time),
        ("cook_time", cook_time),
        ("total_time", total_time),
        ("source", source),
        ("source_url", source_url),
        ("image_url", image_url),
    )
    for field, value in text_fields:
        if value is not None:
            record[field] = _recipe_text(value, field)
    if rating is not None:
        record["rating"] = _recipe_rating(rating)
    if categories is not None:
        record["categories"] = _recipe_categories(categories)
    if on_favorites is not None:
        record["on_favorites"] = _recipe_bool(on_favorites, "on_favorites")
    if is_pinned is not None:
        record["is_pinned"] = _recipe_bool(is_pinned, "is_pinned")
    if scale is not None:
        record["scale"] = _recipe_scale(scale)
    record["hash"] = new_recipe_hash()
    return record


def set_recipe_trash(existing: dict, *, trashed: bool) -> dict:
    """Return the full recipe record with in_trash set and a fresh hash.

    Paprika has no true DELETE endpoint for recipes: a soft delete sets
    ``in_trash: true`` on the full recipe and POSTs it, and restore sets
    ``in_trash: false``. Every key of the live record survives and the
    change-detection hash is replaced with a fresh 64-char hex value so sync
    clients notice the state change.
    """
    if not isinstance(trashed, bool):
        raise ValueError("trashed must be true or false")
    record = dict(existing)
    record["in_trash"] = trashed
    record["hash"] = new_recipe_hash()
    return record


def resolve_recipe_categories(
    values: list[str],
    categories: list[dict],
    existing: list[object] | None = None,
) -> list[str]:
    """Resolve a recipe's category list while preserving the live list shape.

    Live Paprika 4 recipes store category UIDs while older records store
    category names. When ``existing`` is given, its shape decides the output:
    a recipe holding UIDs gets UIDs, one holding names gets names. For a new
    recipe (or a live list with no known category) names resolve to UIDs when
    they match an active category, matching the live Paprika 4 shape. Known
    UIDs and names are canonicalized in the chosen shape; a value matching no
    active category is passed through as given. Order is preserved and
    duplicates are removed. A blank or non-text value raises ValueError.
    """
    if not isinstance(values, list) or not all(
        isinstance(item, str) and item.strip() for item in values
    ):
        raise ValueError("categories must be a list of non-empty category names or UIDs")
    cleaned: list[str] = []
    for raw in values:
        text = raw.strip()
        if text not in cleaned:
            cleaned.append(text)
    by_uid: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    for category in active(categories):
        uid = str(category.get("uid") or "")
        name = str(category.get("name") or "")
        if uid:
            by_uid[uid] = category
            by_uid[uid.casefold()] = category
        if name:
            by_name[name.casefold()] = category
    shape: str | None = None
    if isinstance(existing, (list, tuple)):
        for value in existing:
            text = str(value)
            if text in by_uid or text.casefold() in by_uid:
                shape = "uid"
                break
        if shape is None:
            for value in existing:
                if str(value).casefold() in by_name:
                    shape = "name"
                    break
    if shape is None:
        for value in cleaned:
            if (
                value in by_uid
                or value.casefold() in by_uid
                or value.casefold() in by_name
            ):
                shape = "uid"
                break
    resolved: list[str] = []
    for value in cleaned:
        match = by_uid.get(value) or by_uid.get(value.casefold())
        if match is None:
            match = by_name.get(value.casefold())
        if match is None:
            rendered = value
        elif shape == "name":
            rendered = str(match.get("name") or value)
        else:
            rendered = str(match.get("uid") or value)
        if rendered not in resolved:
            resolved.append(rendered)
    return resolved


def mark_deleted(record: dict) -> dict:
    """Soft delete: the API removes the record from active reads."""
    deleted = dict(record)
    deleted["deleted"] = True
    return deleted


def update_record(existing: dict, **fields) -> dict:
    """Return a full replacement record with only the named fields changed.

    Paprika replaces the whole record on every write, so an edit starts from
    the live record and keeps every key the caller did not name. The
    ``deleted`` key is neither added nor removed: this is an edit, not a
    delete. Callers validate field values before calling.
    """
    record = dict(existing)
    record.update(fields)
    return record


def next_order_flag(records: list[dict]) -> int:
    """The next display order after the highest active record (0 when none)."""
    flags = [
        record.get("order_flag")
        for record in active(records)
        if isinstance(record.get("order_flag"), int)
        and not isinstance(record.get("order_flag"), bool)
    ]
    return max(flags, default=-1) + 1


def create_category_record(
    *, name: str, parent_uid: str | None = None, order_flag: int = 0
) -> dict:
    """Build a new recipe-category record (uid, name, order_flag, parent_uid)."""
    if not name.strip():
        raise ValueError("category name must not be empty")
    return {
        "uid": new_uid(),
        "name": name.strip(),
        "order_flag": order_flag,
        "parent_uid": parent_uid or None,
    }


def parent_would_cycle(categories: list[dict], uid: str, parent_uid: str) -> bool:
    """True when making ``parent_uid`` the parent of ``uid`` closes a cycle.

    Walks the active parent chain upward from ``parent_uid``; finding ``uid``
    on it means the new parent is the category itself or one of its
    descendants. A deleted or unknown row ends the walk without a cycle (the
    caller refuses orphan parents separately).
    """
    by_uid = {str(r.get("uid")): r for r in active(categories)}
    seen: set[str] = set()
    cursor: str | None = str(parent_uid)
    while cursor and cursor not in seen:
        if cursor == str(uid):
            return True
        seen.add(cursor)
        row = by_uid.get(cursor)
        raw_parent = row.get("parent_uid") if row else None
        cursor = str(raw_parent) if raw_parent else None
    return False


def pantry_timestamp(value: str) -> str:
    """Format a YYYY-MM-DD date as Paprika's 'YYYY-MM-DD 00:00:00' stamp."""
    return f"{parse_date(value).isoformat()} 00:00:00"


def create_pantry_item_record(
    *,
    ingredient: str,
    quantity: str = "",
    aisle: str = "",
    purchase_date: str | None = None,
) -> dict:
    """Build a new pantry record with Paprika's documented create subset.

    The live pantry record has eleven keys, but a create sends only the
    documented subset — uid, ingredient, quantity, aisle, purchase_date
    ("YYYY-MM-DD 00:00:00"), expiration_date (null) and in_stock (true).
    An update merges into the live record through update_record, so the keys
    a create never sends (aisle_uid, has_expiration, location_uid, notes)
    survive on edit. ``purchase_date`` omitted means today.
    """
    if not ingredient.strip():
        raise ValueError("pantry ingredient must not be empty")
    if purchase_date is None or not str(purchase_date).strip():
        purchase = pantry_timestamp(Date.today().isoformat())
    else:
        purchase = pantry_timestamp(str(purchase_date))
    return {
        "uid": new_uid(),
        "ingredient": ingredient.strip(),
        "quantity": quantity,
        "aisle": aisle.strip(),
        "purchase_date": purchase,
        "expiration_date": None,
        "in_stock": True,
    }


def create_grocery_list_record(
    *,
    name: str,
    order_flag: int = 0,
    is_default: bool = False,
    reminders_list: str = "",
) -> dict:
    """Build a new grocery-list record (uid, name, order_flag, is_default,
    reminders_list)."""
    if not name.strip():
        raise ValueError("grocery list name must not be empty")
    return {
        "uid": new_uid(),
        "name": name.strip(),
        "order_flag": order_flag,
        "is_default": is_default,
        "reminders_list": reminders_list,
    }


def create_grocery_aisle_record(*, name: str, order_flag: int = 0) -> dict:
    """Build a new grocery-aisle record (uid, name, order_flag)."""
    if not name.strip():
        raise ValueError("grocery aisle name must not be empty")
    return {
        "uid": new_uid(),
        "name": name.strip(),
        "order_flag": order_flag,
    }


def normalize_match_text(value: object) -> str:
    """Lowercase and collapse punctuation/whitespace for advisory name matching."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).split())


def pantry_matches(ingredient_line: str, pantry_items: list[dict]) -> list[dict]:
    """In-stock pantry items whose ingredient phrase appears in the line.

    Advisory whole-word phrase match: both sides are lowercased with
    punctuation collapsed to spaces, and a pantry item matches when its
    normalized ingredient text appears as a whole-word phrase inside the
    normalized line. Deleted and out-of-stock items never match. The order is
    deterministic by ingredient text then uid.
    """
    haystack = f" {normalize_match_text(ingredient_line)} "
    matches: list[dict] = []
    for item in pantry_items:
        if item.get("deleted"):
            continue
        if not item.get("in_stock", True):
            continue
        key = normalize_match_text(item.get("ingredient"))
        if key and f" {key} " in haystack:
            matches.append(item)
    return sorted(
        matches,
        key=lambda item: (
            str(item.get("ingredient") or ""),
            str(item.get("uid") or ""),
        ),
    )


def annotate_ingredient_lines(
    ingredient_lines: list[str], pantry_items: list[dict]
) -> list[dict]:
    """Every ingredient line with matched pantry items or an explicit miss.

    No line is ever dropped: a line with no pantry match is kept with
    ``matched: false`` and an empty ``pantry_matches`` list.
    """
    annotated: list[dict] = []
    for raw in ingredient_lines:
        line = str(raw).strip()
        if not line:
            continue
        matches = pantry_matches(line, pantry_items)
        annotated.append(
            {
                "line": line,
                "matched": bool(matches),
                "pantry_matches": matches,
            }
        )
    return annotated


def duplicate_named(
    records: list[dict], name: str, *, exclude_uid: str | None = None
) -> list[dict]:
    """Active records whose name equals ``name`` (case-insensitive)."""
    wanted = name.strip().casefold()
    return [
        record
        for record in active(records)
        if str(record.get("name", "")).strip().casefold() == wanted
        and str(record.get("uid")) != str(exclude_uid)
    ]


def normalize_aisle(aisles: list[dict], text: str) -> tuple[str, str]:
    """Return the (aisle text, aisle uid) pair to store for a caller's name.

    A grocery record carries the aisle twice: ``aisle`` is the text the list
    shows, and ``aisle_uid`` references a row of the account's own aisle table
    (``/v2/sync/groceryaisles/``, records of uid/name/order_flag). Measured on
    the household account 2026-12-14: of 128 items, 81 had an aisle, and every
    one of those 81 carried an ``aisle_uid`` that exists in that table with the
    text equal to the row's name; the other 47 were empty in both fields. So a
    name that matches a table row is stored the account's own way (canonical
    text plus that row's uid), and any other text is stored as given with an
    empty uid — a shape the API accepts and returns unchanged.
    """
    wanted = str(text).strip()
    if not wanted:
        return "", ""
    for aisle in active(aisles):
        if str(aisle.get("name", "")).strip().casefold() == wanted.casefold():
            return str(aisle.get("name") or wanted), str(aisle.get("uid") or "")
    return wanted, ""


def update_grocery_record(
    existing: dict,
    *,
    name: str | None = None,
    quantity: str | None = None,
    instruction: str | None = None,
    aisle: str | None = None,
    aisle_uid: str = "",
    purchased: bool | None = None,
    ingredient: str | None = None,
    order_flag: int | None = None,
    separate: bool | None = None,
    list_uid: str | None = None,
    recipe_uid: object = UNSET,
    recipe: object = UNSET,
) -> dict:
    """Return the full replacement grocery record with only the requested changes.

    ``existing`` is the live record, so every key it carries survives — the
    live shape has thirteen (aisle, aisle_uid, ingredient, instruction,
    list_uid, name, order_flag, purchased, quantity, recipe, recipe_uid,
    separate, uid), and rebuilding the record from constants instead would
    erase the ones a create never sends (``aisle_uid``, ``recipe``).

    A field left as None (or, for the recipe reference pair, as UNSET) is
    untouched. An empty string clears a text field, and False is a value for
    ``purchased`` and ``separate``, not an absence. Moving an item between
    lists is a ``list_uid`` edit; linking or clearing its recipe is the
    ``recipe_uid``/``recipe`` pair (both written together by the server, both
    None when clearing). The ``deleted`` key is neither added nor removed:
    this is an edit, not a delete.
    """
    if name is not None and not name.strip():
        raise ValueError("grocery item name must not be empty")
    record = dict(existing)
    if name is not None:
        record["name"] = name.strip()
    if quantity is not None:
        record["quantity"] = quantity
    if instruction is not None:
        record["instruction"] = instruction
    if aisle is not None:
        record["aisle"] = aisle
        record["aisle_uid"] = aisle_uid
    if purchased is not None:
        record["purchased"] = purchased
    if ingredient is not None:
        record["ingredient"] = ingredient
    if order_flag is not None:
        record["order_flag"] = order_flag
    if separate is not None:
        record["separate"] = separate
    if list_uid is not None:
        record["list_uid"] = list_uid
    if recipe_uid is not UNSET:
        record["recipe_uid"] = recipe_uid
    if recipe is not UNSET:
        record["recipe"] = recipe
    return record
