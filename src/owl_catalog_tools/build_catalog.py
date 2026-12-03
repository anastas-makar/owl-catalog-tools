#!/usr/bin/env python3

import argparse
import hashlib
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from PIL import Image, UnidentifiedImageError

CATALOG_SCHEMA_VERSION = 1

DEFAULT_IMAGE_REQUEST_TIMEOUT_SECONDS = 10.0
DEFAULT_IMAGE_REQUEST_ATTEMPTS = 3
DEFAULT_IMAGE_VALIDATION_WORKERS = 8
DEFAULT_FURNITURE_ASPECT_RATIO_TOLERANCE = 0.05
MAX_REMOTE_IMAGE_BYTES = 20 * 1024 * 1024

EXPECTED_IMAGE_CONTENT_TYPES = {
    ".gif": {"image/gif"},
    ".jpeg": {"image/jpeg"},
    ".jpg": {"image/jpeg"},
    ".png": {"image/png"},
    ".webp": {"image/webp"},
}

RETRYABLE_HTTP_STATUS_CODES = {
    408,
    429,
    500,
    502,
    503,
    504,
}

JAVA_INT_MIN = -2_147_483_648
JAVA_INT_MAX = 2_147_483_647

CATEGORY_DIRS = {
    "animals": "animals",
    "buildings": "buildings",
    "enemies": "enemies",
    "furniture": "furniture",
    "gardenItems": "garden-items",
    "locations": "locations",
    "maps": "maps",
    "medals": "medals",
    "merchants": "merchants",
    "plants": "plants",
    "pouches": "pouches",
    "quests": "quests",
    "recipes": "recipes",
    "supplies": "supplies",
}


# Вложенные объекты используют разные идентификаторы.
#
# Формат правила:
# category:
#   (
#       parent label,
#       nested field,
#       child label,
#       identifier field,
#   )
NESTED_ID_RULES = {
    "buildings": (
        (
            "Building",
            "rooms",
            "room",
            "templateId",
        ),
        (
            "Building",
            "gardens",
            "garden",
            "templateId",
        ),
    ),
    "locations": (
        (
            "Location",
            "scenes",
            "scene",
            "templateId",
        ),
    ),
    "maps": (
        (
            "Map",
            "locationSlots",
            "location slot",
            "slotId",
        ),
        (
            "Map",
            "enemySlots",
            "enemy slot",
            "slotId",
        ),
    ),
}

LOOT_POOL_CATEGORIES = {
    "buildingLoot": "buildings",
    "mapLoot": "maps",
    "gardenItemLoot": "gardenItems",
    "plantLoot": "plants",
    "furnitureLoot": "furniture",
    "recipeLoot": "recipes",
    "locationLoot": "locations",
}

ACQUISITION_SOURCE_CATEGORIES = {
    "buildings",
    "furniture",
    "gardenItems",
    "locations",
    "maps",
    "plants",
    "recipes",
}

BUILDING_TYPES = {
    "HOUSE",
    "FORTRESS",
}

LOCATION_TYPES = {
    "PARK",
    "MONUMENT",
    "LANDMARK",
    "PAVILION",
    "CAVE",
    "FOUNTAIN",
    "RESORT",
    "WATERFALL",
    "RUINS",
    "WATER_LOCATION",
}

LOCATION_SLOT_MODES = {
    "FIXED",
    "RANDOM",
}

GARDEN_TYPES = {
    "KITCHEN_GARDEN",
    "GARDEN",
    "POOL",
}

GARDEN_ITEM_TYPES = {
    "TREE",
    "FISH",
    "WATER_PLANT",
    "HIVE",
    "ANIMAL_HOUSE",
    "NEST",
    "MUSHROOM",
}

GARDEN_ITEM_GARDEN_TYPES = {
    "GARDEN",
    "POOL",
}

FURNITURE_TYPES = {
    "REFRIGERATOR",
    "OTHER",
}

MERCHANT_PRODUCT_TYPES = {
    "BUILDINGS",
    "MAPS",
    "LOCATIONS",
    "GARDEN_ITEMS",
    "PLANTS",
    "RECIPES",
    "FURNITURE",
}

EFFECT_TYPES = {
    "HEAL",
    "DAMAGE",
    "NO_EFFECT",
}

POUCH = "POUCH"
SHOP = "SHOP"
QUEST_REWARD = "QUEST_REWARD"
EXPEDITION_REWARD = "EXPEDITION_REWARD"

ACQUISITION_SOURCES = {
    POUCH,
    SHOP,
    QUEST_REWARD,
    EXPEDITION_REWARD,
}

class CatalogValidationError(Exception):
    pass


LOCALE_PATTERN = re.compile(
    r"[a-z]{2,3}(?:-[a-z0-9]+)*"
)
RELEASE_VERSION_PATTERN = re.compile(
    r"catalog-(?P<locale>[a-z]{2,3}(?:-[a-z0-9]+)*)-"
    r"v[0-9]+\.[0-9]+\.[0-9]+"
)


def normalize_locale(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogValidationError("locale is required")

    normalized = value.strip().replace("_", "-").lower()

    if LOCALE_PATTERN.fullmatch(normalized) is None:
        raise CatalogValidationError(
            "locale must be a lowercase language tag, "
            "for example 'ru' or 'en'"
        )

    return normalized


def validate_version_locale(
        version: str,
        locale: str,
) -> None:
    if not isinstance(version, str) or not version.strip():
        raise CatalogValidationError("version is required")

    # Ветки и pull request собираются с версиями dev-<sha>.
    # Строгое соглашение применяется только к релизным версиям.
    if not version.startswith("catalog-"):
        return

    match = RELEASE_VERSION_PATTERN.fullmatch(version)

    if match is None:
        raise CatalogValidationError(
            "release version must match catalog-<locale>-vX.Y.Z, "
            "for example catalog-ru-v0.1.4"
        )

    version_locale = match.group("locale")

    if version_locale != locale:
        raise CatalogValidationError(
            f"version locale '{version_locale}' does not match "
            f"catalog locale '{locale}'"
        )


def validate_acquisition_sources(
        catalog: dict[str, list[dict[str, Any]]],
) -> None:
    for category_name, items in catalog.items():
        for item in items:
            template_id = item["templateId"]

            if (
                    "allowedAcquisitionSources" in item
                    and category_name
                    not in ACQUISITION_SOURCE_CATEGORIES
            ):
                raise CatalogValidationError(
                    f"{category_name} '{template_id}': "
                    f"allowedAcquisitionSources is not allowed "
                    f"for this category"
                )

            sources = item.get(
                "allowedAcquisitionSources"
            )

            if sources is None:
                continue

            if not isinstance(sources, list):
                raise CatalogValidationError(
                    f"{category_name} '{template_id}': "
                    f"allowedAcquisitionSources must "
                    f"be an array or null"
                )

            seen_sources: set[str] = set()

            for index, source in enumerate(sources):
                source = require_non_blank_string(
                    f"{category_name} '{template_id}'",
                    f"allowedAcquisitionSources[{index}]",
                    source,
                )

                if source not in ACQUISITION_SOURCES:
                    raise CatalogValidationError(
                        f"{category_name} '{template_id}': unknown "
                        f"acquisition source '{source}' at index {index}"
                    )

                if source in seen_sources:
                    raise CatalogValidationError(
                        f"{category_name} '{template_id}': duplicate "
                        f"acquisition source '{source}'"
                    )

                seen_sources.add(source)

def require_object_list(
        source: str,
        field_name: str,
        value: Any,
) -> list[dict[str, Any]]:
    """
    Возвращает массив объектов.

    Отсутствующее поле и null трактуются как пустой массив.
    Любое другое значение считается ошибкой схемы.
    """
    if value is None:
        return []

    if not isinstance(value, list):
        raise CatalogValidationError(
            f"{source}: field '{field_name}' must be an array"
        )

    result: list[dict[str, Any]] = []

    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise CatalogValidationError(
                f"{source}: field '{field_name}' item "
                f"at index {index} must be an object"
            )

        result.append(item)

    return result

def require_integer(
        source: str,
        field_name: str,
        value: Any,
) -> int:
    if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or value < JAVA_INT_MIN
            or value > JAVA_INT_MAX
    ):
        raise CatalogValidationError(
            f"{source}: {field_name} must be "
            f"a 32-bit integer"
        )

    return value

def require_non_negative_integer(
        source: str,
        field_name: str,
        value: Any,
) -> int:
    value = require_integer(
        source,
        field_name,
        value,
    )

    if value < 0:
        raise CatalogValidationError(
            f"{source}: {field_name} must be "
            f"a non-negative integer"
        )

    return value

def require_fraction(
        source: str,
        field_name: str,
        value: Any,
) -> float:
    if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not 0 < value <= 1
    ):
        raise CatalogValidationError(
            f"{source}: {field_name} must be "
            f"a number greater than 0 and at most 1"
        )

    return float(value)

def require_non_blank_string(
        source: str,
        field_name: str,
        value: Any,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogValidationError(
            f"{source}: missing or invalid {field_name}"
        )

    return value

def require_coordinate(
        source: str,
        field_name: str,
        value: Any,
) -> float:
    if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not 0 <= value <= 1
    ):
        raise CatalogValidationError(
            f"{source}: {field_name} must be "
            f"a number between 0 and 1"
        )

    return float(value)

def require_positive_integer(
        source: str,
        field_name: str,
        value: Any,
) -> int:
    value = require_integer(
        source,
        field_name,
        value,
    )

    if value < 1:
        raise CatalogValidationError(
            f"{source}: {field_name} must be "
            f"a positive integer"
        )

    return value


def require_complete_unique_location_assignment(
        map_source: str,
        candidates_by_slot: list[tuple[str, list[str]]],
) -> None:
    """Require a distinct location template for every RANDOM slot."""
    if _has_complete_unique_location_assignment(candidates_by_slot):
        return

    location_to_slot: dict[str, int] = {}

    def assign(
            slot_index: int,
            visited_locations: set[str],
    ) -> bool:
        for location_id in candidates_by_slot[slot_index][1]:
            if location_id in visited_locations:
                continue

            visited_locations.add(location_id)
            previous_slot = location_to_slot.get(location_id)

            if previous_slot is None or assign(
                    previous_slot,
                    visited_locations,
            ):
                location_to_slot[location_id] = slot_index
                return True

        return False

    for slot_index in range(len(candidates_by_slot)):
        assign(slot_index, set())

    matched_slot_indexes = set(location_to_slot.values())

    unmatched_slot_ids = [
        slot_id
        for index, (slot_id, _) in enumerate(candidates_by_slot)
        if index not in matched_slot_indexes
    ]

    raise CatalogValidationError(
        f"{map_source}: RANDOM location slots cannot all be filled "
        f"with unique locations after reserving FIXED locations; "
        f"matched {len(matched_slot_indexes)} of "
        f"{len(candidates_by_slot)}, unmatched slots: "
        f"{unmatched_slot_ids}"
    )


def _has_complete_unique_location_assignment(
        candidates_by_slot: list[tuple[str, list[str]]],
) -> bool:
    """Return whether every slot can receive a distinct location."""
    location_to_slot: dict[str, int] = {}

    def assign(
            slot_index: int,
            visited_locations: set[str],
    ) -> bool:
        for location_id in candidates_by_slot[slot_index][1]:
            if location_id in visited_locations:
                continue

            visited_locations.add(location_id)
            previous_slot = location_to_slot.get(location_id)

            if previous_slot is None or assign(
                    previous_slot,
                    visited_locations,
            ):
                location_to_slot[location_id] = slot_index
                return True

        return False

    for slot_index in range(len(candidates_by_slot)):
        assign(slot_index, set())

    return len(set(location_to_slot.values())) == len(candidates_by_slot)


def validate_unacquirable_location_map_reachability(
        catalog: dict[str, list[dict[str, Any]]],
) -> None:
    """Require every location unavailable from acquisition sources to be
    placeable on at least one map.

    A RANDOM candidate counts only if pinning that location to the slot still
    leaves a complete unique assignment for every other RANDOM slot.
    """
    maps = catalog["maps"]
    locations = catalog["locations"]

    for location in locations:
        if location.get("allowedAcquisitionSources") != []:
            continue

        location_id = location["templateId"]

        reachable = False
        for map_item in maps:
            slots = map_item.get("locationSlots") or []
            fixed_ids = {
                slot.get("fixedLocationTemplateId")
                for slot in slots
                if slot.get("mode") == "FIXED"
            }
            if location_id in fixed_ids:
                reachable = True
                break

            random_candidates: list[tuple[str, list[str]]] = []
            for slot in slots:
                if slot.get("mode") != "RANDOM":
                    continue
                allowed_types = slot.get("allowedTypes")
                required_tags = set(slot.get("requiredTags") or [])
                candidates = [
                    candidate["templateId"]
                    for candidate in locations
                    if (
                        allowed_types is None
                        or candidate.get("type") in allowed_types
                    )
                    and required_tags <= set(candidate.get("tags") or [])
                    and candidate["templateId"] not in fixed_ids
                ]
                random_candidates.append((slot["slotId"], candidates))

            for index, (_, candidates) in enumerate(random_candidates):
                if location_id not in candidates:
                    continue

                pinned_candidates = [
                    (slot_id, other_candidates)
                    for other_index, (slot_id, other_candidates)
                    in enumerate(random_candidates)
                    if other_index != index
                ]
                pinned_candidates = [
                    (
                        slot_id,
                        [
                            candidate_id
                            for candidate_id in other_candidates
                            if candidate_id != location_id
                        ],
                    )
                    for slot_id, other_candidates in pinned_candidates
                ]

                if _has_complete_unique_location_assignment(pinned_candidates):
                    reachable = True
                    break

            if reachable:
                break

        if not reachable:
            raise CatalogValidationError(
                f"Location '{location_id}': allowedAcquisitionSources is "
                f"empty, but the location cannot appear on any map"
            )

def load_category(
        root: Path,
        directory_name: str,
) -> list[dict[str, Any]]:
    directory = root / directory_name

    if not directory.exists():
        return []

    result: list[dict[str, Any]] = []

    for path in sorted(directory.rglob("*.json")):
        try:
            with path.open("r", encoding="utf-8") as file:
                value = json.load(file)
        except json.JSONDecodeError as exc:
            raise CatalogValidationError(
                f"Invalid JSON in {path}: {exc}"
            ) from exc

        if not isinstance(value, dict):
            raise CatalogValidationError(
                f"{path}: root JSON value must be an object"
            )

        require_non_blank_string(
            str(path),
            "templateId",
            value.get("templateId"),
        )

        result.append(value)

    return result


def index_by_template_id(
        category_name: str,
        items: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}

    for item in items:
        template_id = item["templateId"]

        if template_id in result:
            raise CatalogValidationError(
                f"Duplicate templateId '{template_id}' "
                f"in category '{category_name}'"
            )

        result[template_id] = item

    return result


def require_reference(
        source: str,
        reference: Any,
        target_name: str,
        target_ids: set[str],
) -> None:
    if reference is None:
        return

    reference_id = require_non_blank_string(
        source,
        f"{target_name} templateId reference",
        reference,
    )

    if reference_id not in target_ids:
        raise CatalogValidationError(
            f"{source}: references unknown {target_name} "
            f"templateId '{reference_id}'"
        )

def require_required_reference(
        source: str,
        reference: Any,
        target_name: str,
        target_ids: set[str],
) -> None:
    reference_id = require_non_blank_string(
        source,
        f"{target_name} templateId reference",
        reference,
    )

    if reference_id not in target_ids:
        raise CatalogValidationError(
            f"{source}: references unknown "
            f"{target_name} templateId "
            f"'{reference_id}'"
        )

def validate_unique_nested_ids(
        parent_source: str,
        field_name: str,
        child_label: str,
        id_field: str,
        children: list[dict[str, Any]],
) -> None:
    """
    Проверяет наличие и уникальность идентификатора
    вложенной сущности в пределах её родителя.

    Например:

    building + rooms + templateId
    map + locationSlots + slotId
    map + enemySlots + slotId
    """
    seen: set[str] = set()

    for index, child in enumerate(children):
        child_source = (
            f"{parent_source}, {child_label} at index {index}"
        )

        child_id = require_non_blank_string(
            child_source,
            id_field,
            child.get(id_field),
        )

        if child_id in seen:
            raise CatalogValidationError(
                f"{parent_source}: duplicate {child_label} "
                f"{id_field} '{child_id}' "
                f"in field '{field_name}'"
            )

        seen.add(child_id)


def validate_nested_identifiers(
        catalog: dict[str, list[dict[str, Any]]],
) -> None:
    """
    Применяет правила из NESTED_ID_RULES.

    Здесь намеренно нет общего требования templateId
    для любого объекта, находящегося внутри массива.
    """
    for category, rules in NESTED_ID_RULES.items():
        for item in catalog[category]:
            parent_id = item["templateId"]

            for (
                    parent_label,
                    field_name,
                    child_label,
                    id_field,
            ) in rules:
                parent_source = (
                    f"{parent_label} '{parent_id}'"
                )

                children = require_object_list(
                    parent_source,
                    field_name,
                    item.get(field_name),
                )

                validate_unique_nested_ids(
                    parent_source=parent_source,
                    field_name=field_name,
                    child_label=child_label,
                    id_field=id_field,
                    children=children,
                )


def validate_image_reference(
        source: str,
        value: dict[str, Any],
        require_image_key: bool,
) -> None:
    """
    Проверяет один объект, в котором найдено одно из полей:
    imageKey, sourceImageUrl или устаревшее imageUrl.

    В develop разрешено ровно одно из:
    - imageKey;
    - sourceImageUrl.

    В строгом релизном режиме разрешён только imageKey.
    """
    if "imageUrl" in value:
        raise CatalogValidationError(
            f"{source}: field 'imageUrl' is not allowed in catalog; "
            f"use 'sourceImageUrl' for a temporary contributor URL "
            f"or 'imageKey' for the final S3 object"
        )

    has_image_key_field = "imageKey" in value
    has_source_url_field = "sourceImageUrl" in value

    if has_image_key_field and has_source_url_field:
        raise CatalogValidationError(
            f"{source}: use either imageKey or "
            f"sourceImageUrl, not both"
        )

    if not has_image_key_field and not has_source_url_field:
        return

    if has_image_key_field:
        image_key = require_non_blank_string(
            source,
            "imageKey",
            value.get("imageKey"),
        )

        if "://" in image_key:
            raise CatalogValidationError(
                f"{source}: imageKey must not be a URL"
            )

        if image_key.startswith("/"):
            raise CatalogValidationError(
                f"{source}: imageKey must not start with '/'"
            )

        if "\\" in image_key:
            raise CatalogValidationError(
                f"{source}: imageKey must use '/' separators"
            )

        if ".." in PurePosixPath(image_key).parts:
            raise CatalogValidationError(
                f"{source}: imageKey must not contain '..'"
            )

        return

    source_image_url = require_non_blank_string(
        source,
        "sourceImageUrl",
        value.get("sourceImageUrl"),
    )

    if require_image_key:
        raise CatalogValidationError(
            f"{source}: sourceImageUrl is not allowed "
            f"in a release; upload the image to S3 "
            f"and replace it with imageKey"
        )

    if not source_image_url.startswith(
            ("https://", "http://")
    ):
        raise CatalogValidationError(
            f"{source}: sourceImageUrl must be "
            f"an HTTP or HTTPS URL"
        )


def validate_image_references_recursively(
        value: Any,
        source: str,
        require_image_keys: bool,
) -> None:
    """
    Рекурсивно обходит весь объект каталога.

    Поэтому отдельно перечислять buildings, rooms, gardens,
    scenes и будущие вложенные объекты не требуется:
    любое встретившееся imageKey/sourceImageUrl будет проверено.
    """
    if isinstance(value, dict):
        if (
                "imageKey" in value
                or "sourceImageUrl" in value
                or "imageUrl" in value
        ):
            validate_image_reference(
                source=source,
                value=value,
                require_image_key=require_image_keys,
            )

        for field_name, child in value.items():
            if field_name in {
                "imageKey",
                "sourceImageUrl",
                "imageUrl",
            }:
                continue

            validate_image_references_recursively(
                value=child,
                source=f"{source}.{field_name}",
                require_image_keys=require_image_keys,
            )

        return

    if isinstance(value, list):
        for index, child in enumerate(value):
            validate_image_references_recursively(
                value=child,
                source=f"{source}[{index}]",
                require_image_keys=require_image_keys,
            )


def validate_all_image_references(
        catalog: dict[str, list[dict[str, Any]]],
        require_image_keys: bool,
) -> None:
    """
    Запускает рекурсивный обход для каждой корневой
    каталожной сущности.
    """
    for category_name, items in catalog.items():
        for item in items:
            template_id = item["templateId"]

            validate_image_references_recursively(
                value=item,
                source=f"{category_name} '{template_id}'",
                require_image_keys=require_image_keys,
            )


def collect_image_key_sources(
        value: Any,
        source: str,
        result: dict[str, list[str]],
) -> None:
    """Collect every imageKey and the catalog paths that use it."""
    if isinstance(value, dict):
        image_key = value.get("imageKey")

        if isinstance(image_key, str) and image_key.strip():
            result.setdefault(image_key, []).append(source)

        for field_name, child in value.items():
            if field_name == "imageKey":
                continue

            collect_image_key_sources(
                child,
                f"{source}.{field_name}",
                result,
            )

        return

    if isinstance(value, list):
        for index, child in enumerate(value):
            collect_image_key_sources(
                child,
                f"{source}[{index}]",
                result,
            )


def build_image_url(
        image_base_url: str,
        image_key: str,
) -> str:
    base_url = image_base_url.strip()

    if not base_url.startswith(("https://", "http://")):
        raise CatalogValidationError(
            "image base URL must start with http:// or https://"
        )

    return (
        f"{base_url.rstrip('/')}/"
        f"{quote(image_key, safe='/')}"
    )


def fetch_remote_image(
        image_key: str,
        image_url: str,
        download: bool,
        timeout_seconds: float,
        attempts: int,
) -> tuple[str, bytes | None]:
    method = "GET" if download else "HEAD"
    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        request = Request(
            image_url,
            method=method,
            headers={
                "User-Agent": "owl-catalog-tools/0.2",
                "Accept": "image/*",
            },
        )

        try:
            with urlopen(
                    request,
                    timeout=timeout_seconds,
            ) as response:
                content_type = (
                    response.headers
                    .get_content_type()
                    .lower()
                )

                content_length = response.headers.get(
                    "Content-Length"
                )

                if content_length is not None:
                    try:
                        declared_length = int(content_length)
                    except ValueError:
                        declared_length = None

                    if (
                            declared_length is not None
                            and declared_length > MAX_REMOTE_IMAGE_BYTES
                    ):
                        raise CatalogValidationError(
                            f"imageKey '{image_key}': remote image is "
                            f"too large ({declared_length} bytes; maximum "
                            f"is {MAX_REMOTE_IMAGE_BYTES} bytes)"
                        )

                if not download:
                    return content_type, None

                image_bytes = response.read(
                    MAX_REMOTE_IMAGE_BYTES + 1
                )

                if len(image_bytes) > MAX_REMOTE_IMAGE_BYTES:
                    raise CatalogValidationError(
                        f"imageKey '{image_key}': remote image is too "
                        f"large (maximum is {MAX_REMOTE_IMAGE_BYTES} bytes)"
                    )

                return content_type, image_bytes

        except HTTPError as error:
            last_error = error

            if (
                    error.code not in RETRYABLE_HTTP_STATUS_CODES
                    or attempt == attempts
            ):
                raise CatalogValidationError(
                    f"imageKey '{image_key}': S3 returned HTTP "
                    f"{error.code} for {image_url}"
                ) from error

        except (URLError, OSError, HTTPException) as error:
            last_error = error

            if attempt == attempts:
                raise CatalogValidationError(
                    f"imageKey '{image_key}': cannot access S3 image "
                    f"after {attempts} attempts: {error}"
                ) from error

        if attempt < attempts:
            time.sleep(0.25 * attempt)

    raise CatalogValidationError(
        f"imageKey '{image_key}': cannot access S3 image: "
        f"{last_error}"
    )


def validate_image_content_type(
        image_key: str,
        content_type: str,
) -> None:
    suffix = PurePosixPath(image_key).suffix.lower()
    expected_types = EXPECTED_IMAGE_CONTENT_TYPES.get(suffix)

    if expected_types is not None:
        if content_type not in expected_types:
            expected = " or ".join(sorted(expected_types))
            raise CatalogValidationError(
                f"imageKey '{image_key}': invalid Content-Type "
                f"'{content_type}', expected {expected}"
            )

        return

    if not content_type.startswith("image/"):
        raise CatalogValidationError(
            f"imageKey '{image_key}': invalid Content-Type "
            f"'{content_type}', expected an image/* type"
        )


def read_image_dimensions(
        image_key: str,
        image_bytes: bytes,
) -> tuple[int, int]:
    try:
        with Image.open(BytesIO(image_bytes)) as image:
            image.verify()

        with Image.open(BytesIO(image_bytes)) as image:
            return image.size
    except (
            UnidentifiedImageError,
            OSError,
            Image.DecompressionBombError,
    ) as error:
        raise CatalogValidationError(
            f"imageKey '{image_key}': the S3 object is not a valid "
            f"supported image: {error}"
        ) from error


def validate_furniture_aspect_ratio(
        furniture: dict[str, Any],
        image_width: int,
        image_height: int,
        tolerance: float,
) -> None:
    furniture_id = furniture["templateId"]
    catalog_width = float(furniture["width"])
    catalog_height = float(furniture["height"])
    image_ratio = image_width / image_height
    catalog_ratio = catalog_width / catalog_height
    difference = abs(catalog_ratio - image_ratio) / image_ratio

    if difference > tolerance:
        raise CatalogValidationError(
            f"Furniture '{furniture_id}': aspect ratio mismatch: "
            f"catalog width/height = {catalog_width:g}/"
            f"{catalog_height:g} ({catalog_ratio:.4f}), image "
            f"{furniture['imageKey']} = {image_width}x{image_height} "
            f"({image_ratio:.4f}), difference = "
            f"{difference * 100:.1f}%, allowed = "
            f"{tolerance * 100:.1f}%"
        )


def validate_s3_images(
        catalog: dict[str, list[dict[str, Any]]],
        image_base_url: str,
        furniture_aspect_ratio_tolerance: float,
        timeout_seconds: float = (
            DEFAULT_IMAGE_REQUEST_TIMEOUT_SECONDS
        ),
        attempts: int = DEFAULT_IMAGE_REQUEST_ATTEMPTS,
        workers: int = DEFAULT_IMAGE_VALIDATION_WORKERS,
) -> None:
    """
    Check every imageKey against public S3 and compare furniture
    pixel dimensions with catalog width/height.
    """
    if not 0 <= furniture_aspect_ratio_tolerance <= 1:
        raise CatalogValidationError(
            "furniture aspect-ratio tolerance must be between 0 and 1"
        )

    if timeout_seconds <= 0:
        raise CatalogValidationError(
            "image request timeout must be greater than 0"
        )

    if attempts < 1:
        raise CatalogValidationError(
            "image request attempts must be at least 1"
        )

    if workers < 1:
        raise CatalogValidationError(
            "image validation workers must be at least 1"
        )

    image_sources: dict[str, list[str]] = {}

    for category_name, items in catalog.items():
        for item in items:
            collect_image_key_sources(
                item,
                f"{category_name} '{item['templateId']}'",
                image_sources,
            )

    furniture_by_image_key: dict[
        str,
        list[dict[str, Any]],
    ] = {}

    for furniture in catalog["furniture"]:
        image_key = furniture.get("imageKey")

        if isinstance(image_key, str) and image_key.strip():
            furniture_by_image_key.setdefault(
                image_key,
                [],
            ).append(furniture)

    def validate_one_image(image_key: str) -> None:
        image_url = build_image_url(
            image_base_url,
            image_key,
        )
        furniture_items = furniture_by_image_key.get(
            image_key,
            [],
        )
        content_type, image_bytes = fetch_remote_image(
            image_key=image_key,
            image_url=image_url,
            download=bool(furniture_items),
            timeout_seconds=timeout_seconds,
            attempts=attempts,
        )
        validate_image_content_type(
            image_key,
            content_type,
        )

        if not furniture_items:
            return

        assert image_bytes is not None
        image_width, image_height = read_image_dimensions(
            image_key,
            image_bytes,
        )

        for furniture in furniture_items:
            validate_furniture_aspect_ratio(
                furniture,
                image_width,
                image_height,
                furniture_aspect_ratio_tolerance,
            )

    # URL order is kept deterministic for error reporting, while a small
    # worker pool prevents a large catalog from making hundreds of slow
    # sequential S3 requests.
    with ThreadPoolExecutor(max_workers=workers) as executor:
        list(executor.map(
            validate_one_image,
            sorted(image_sources),
        ))

def acquisition_source_allowed(
        item: dict[str, Any],
        source: str,
) -> bool:
    allowed_sources = item.get(
        "allowedAcquisitionSources"
    )

    # Нет белого списка — разрешён любой источник.
    if allowed_sources is None:
        return True

    if not isinstance(allowed_sources, list):
        raise CatalogValidationError(
            "allowedAcquisitionSources must be an array or null"
        )

    return source in allowed_sources

def validate_loot_bundle(
        source: str,
        bundle: Any,
        acquisition_source: str,
        indexes: dict[str, dict[str, dict[str, Any]]],
) -> None:
    if bundle is None:
        return

    if not isinstance(bundle, dict):
        raise CatalogValidationError(
            f"{source}: loot bundle must be an object"
        )

    known_pools = set(LOOT_POOL_CATEGORIES) | {
        "diamondLoot"
    }

    unknown_pools = set(bundle) - known_pools

    if unknown_pools:
        raise CatalogValidationError(
            f"{source}: unknown loot field(s): "
            f"{sorted(unknown_pools)}"
        )

    has_loot = any(
        bundle.get(pool_name) is not None
        for pool_name in known_pools
    )

    if not has_loot:
        raise CatalogValidationError(
            f"{source}: loot bundle contains no loot"
        )

    for pool_name, category_name in LOOT_POOL_CATEGORIES.items():
        pool = bundle.get(pool_name)

        if pool is None:
            continue

        if not isinstance(pool, dict):
            raise CatalogValidationError(
                f"{source}, {pool_name}: must be an object"
            )

        amount = pool.get("amount")

        if amount is not None:
            amount = require_positive_integer(
                f"{source}, {pool_name}",
                "amount",
                amount,
            )

        # null означает один выбранный шаблон.
        effective_amount = (
            amount if amount is not None else 1
        )

        drop_chance = pool.get("dropChance")

        if drop_chance is not None:
            if (
                    not isinstance(drop_chance, (int, float))
                    or isinstance(drop_chance, bool)
                    or not 0 <= drop_chance <= 1
            ):
                raise CatalogValidationError(
                    f"{source}, {pool_name}: "
                    f"dropChance must be between 0 and 1"
                )

        template_ids = pool.get("templateIds")

        if template_ids is None:
            # Можно выбирать из всех шаблонов категории,
            # разрешённых для данного источника.
            available = [
                template_id
                for template_id, item
                in indexes[category_name].items()
                if acquisition_source_allowed(
                    item,
                    acquisition_source,
                )
            ]

            if len(available) < effective_amount:
                raise CatalogValidationError(
                    f"{source}, {pool_name}: "
                    f"amount is {effective_amount}, but only "
                    f"{len(available)} {category_name} "
                    f"template(s) are available through "
                    f"{acquisition_source}"
                )

            continue

        if not isinstance(template_ids, list):
            raise CatalogValidationError(
                f"{source}, {pool_name}: "
                f"templateIds must be an array or null"
            )

        if not template_ids:
            raise CatalogValidationError(
                f"{source}, {pool_name}: "
                f"templateIds must not be empty"
            )

        seen_template_ids: set[str] = set()

        for index, template_id in enumerate(template_ids):
            template_id = require_non_blank_string(
                f"{source}, {pool_name}",
                f"templateIds[{index}]",
                template_id,
            )

            if template_id in seen_template_ids:
                raise CatalogValidationError(
                    f"{source}, {pool_name}: "
                    f"duplicate templateId '{template_id}'"
                )

            seen_template_ids.add(template_id)

            item = indexes[category_name].get(template_id)

            if item is None:
                raise CatalogValidationError(
                    f"{source}, {pool_name}: unknown "
                    f"{category_name} templateId "
                    f"'{template_id}'"
                )

            if not acquisition_source_allowed(
                    item,
                    acquisition_source,
            ):
                raise CatalogValidationError(
                    f"{source}, {pool_name}: "
                    f"'{template_id}' is not available "
                    f"through {acquisition_source}"
                )

        if len(seen_template_ids) < effective_amount:
            raise CatalogValidationError(
                f"{source}, {pool_name}: "
                f"amount is {effective_amount}, but "
                f"templateIds contains only "
                f"{len(seen_template_ids)} template(s)"
            )

    validate_diamond_loot(
        source=source,
        bundle=bundle,
    )

def validate_diamond_loot(
        source: str,
        bundle: dict[str, Any],
) -> None:
    pool = bundle.get("diamondLoot")

    if pool is None:
        return

    if not isinstance(pool, dict):
        raise CatalogValidationError(
            f"{source}, diamondLoot: must be an object"
        )

    amount = require_positive_integer(
        f"{source}, diamondLoot",
        "amount",
        pool.get("amount"),
    )

    drop_chance = pool.get("dropChance")

    if drop_chance is not None and (
            not isinstance(drop_chance, (int, float))
            or isinstance(drop_chance, bool)
            or not 0 <= drop_chance <= 1
    ):
        raise CatalogValidationError(
            f"{source}, diamondLoot: "
            f"dropChance must be between 0 and 1"
        )

def validate_catalog(
        catalog: dict[str, list[dict[str, Any]]],
        require_image_keys: bool,
) -> None:
    indexes = {
        category: index_by_template_id(
            category,
            items,
        )
        for category, items in catalog.items()
    }

    validate_acquisition_sources(catalog)
    validate_nested_identifiers(catalog)

    # Рекурсивно обходит все категории, включая
    # buildings, rooms, gardens и другие вложенные объекты.
    validate_all_image_references(
        catalog,
        require_image_keys=require_image_keys,
    )

    validate_merchants(
        catalog["merchants"],
        require_image_keys=require_image_keys,
    )

    location_ids = set(indexes["locations"])
    medal_ids = set(indexes["medals"])
    supply_ids = set(indexes["supplies"])
    quest_ids = set(indexes["quests"])

    if not catalog["pouches"]:
        raise CatalogValidationError(
            "catalog.pouches must contain at least one pouch"
        )

    # Pouches are decorative catalog templates. They are not player-world
    # entities and are never granted or copied into user_* collections.
    for pouch in catalog["pouches"]:
        pouch_id = pouch["templateId"]
        pouch_source = f"Pouch '{pouch_id}'"

        if (
                "imageKey" not in pouch
                and "sourceImageUrl" not in pouch
        ):
            raise CatalogValidationError(
                f"{pouch_source}: pouch image is required"
            )

        tags = pouch.get("tags")

        if not isinstance(tags, list) or not tags:
            raise CatalogValidationError(
                f"{pouch_source}: tags must be a non-empty array"
            )

        seen_tags: set[str] = set()

        for index, tag in enumerate(tags):
            tag = require_non_blank_string(
                pouch_source,
                f"tags[{index}]",
                tag,
            )

            if tag in seen_tags:
                raise CatalogValidationError(
                    f"{pouch_source}: duplicate tag '{tag}'"
                )

            seen_tags.add(tag)


    # Enemies
    enemy_tag_sets: list[set[str]] = []

    for enemy in catalog["enemies"]:
        enemy_id = enemy["templateId"]
        enemy_source = f"Enemy '{enemy_id}'"

        require_non_blank_string(
            enemy_source,
            "name",
            enemy.get("name"),
        )

        require_non_blank_string(
            enemy_source,
            "description",
            enemy.get("description"),
        )

        if (
                "imageKey" not in enemy
                and "sourceImageUrl" not in enemy
        ):
            raise CatalogValidationError(
                f"{enemy_source}: enemy image is required"
            )

        require_positive_integer(
            enemy_source,
            "health",
            enemy.get("health"),
        )

        require_positive_integer(
            enemy_source,
            "damage",
            enemy.get("damage"),
        )

        if "type" in enemy:
            raise CatalogValidationError(
                f"{enemy_source}: field 'type' is not allowed; "
                f"enemy types are no longer used"
            )

        tags = enemy.get("tags")
        tag_set: set[str] = set()

        if tags is not None:
            if not isinstance(tags, list):
                raise CatalogValidationError(
                    f"{enemy_source}: tags must be an array or null"
                )

            for index, tag in enumerate(tags):
                tag = require_non_blank_string(
                    enemy_source,
                    f"tags[{index}]",
                    tag,
                )

                if tag in tag_set:
                    raise CatalogValidationError(
                        f"{enemy_source}: duplicate tag '{tag}'"
                    )

                tag_set.add(tag)

        enemy_tag_sets.append(tag_set)

    # Buildings
    for building in catalog["buildings"]:
        building_id = building["templateId"]
        building_source = f"Building '{building_id}'"

        require_non_blank_string(
            building_source,
            "name",
            building.get("name"),
        )

        if (
                "imageKey" not in building
                and "sourceImageUrl" not in building
        ):
            raise CatalogValidationError(
                f"{building_source}: building image is required"
            )

        require_positive_integer(
            building_source,
            "cost",
            building.get("cost"),
        )

        building_type = require_non_blank_string(
            building_source,
            "type",
            building.get("type"),
        )

        if building_type not in BUILDING_TYPES:
            raise CatalogValidationError(
                f"{building_source}: unknown building type "
                f"'{building_type}'"
            )

        rooms = require_object_list(
            building_source,
            "rooms",
            building.get("rooms"),
        )

        gardens = require_object_list(
            building_source,
            "gardens",
            building.get("gardens"),
        )

        if building_type == "HOUSE" and len(rooms) < 1:
            raise CatalogValidationError(
                f"{building_source}: HOUSE must have "
                f"at least one room"
            )

        if building_type == "FORTRESS" and len(rooms) < 2:
            raise CatalogValidationError(
                f"{building_source}: FORTRESS must have "
                f"at least two rooms"
            )

        room_numbers: set[int] = set()

        for room in rooms:
            room_source = (
                f"{building_source}, room "
                f"'{room.get('templateId')}'"
            )

            require_non_blank_string(
                room_source,
                "name",
                room.get("name"),
            )

            if (
                    "imageKey" not in room
                    and "sourceImageUrl" not in room
            ):
                raise CatalogValidationError(
                    f"{room_source}: room image is required"
                )

            room_number = require_integer(
                room_source,
                "roomNumber",
                room.get("roomNumber"),
            )

            if room_number in room_numbers:
                raise CatalogValidationError(
                    f"{building_source}: duplicate roomNumber "
                    f"{room_number}"
                )

            room_numbers.add(room_number)

        garden_numbers: set[int] = set()
        garden_types: list[str] = []

        for garden in gardens:
            garden_source = (
                f"{building_source}, garden "
                f"'{garden.get('templateId')}'"
            )

            require_non_blank_string(
                garden_source,
                "name",
                garden.get("name"),
            )

            if (
                    "imageKey" not in garden
                    and "sourceImageUrl" not in garden
            ):
                raise CatalogValidationError(
                    f"{garden_source}: garden image is required"
                )

            garden_number = require_integer(
                garden_source,
                "gardenNumber",
                garden.get("gardenNumber"),
            )

            if garden_number in garden_numbers:
                raise CatalogValidationError(
                    f"{building_source}: duplicate gardenNumber "
                    f"{garden_number}"
                )

            garden_numbers.add(garden_number)

            garden_type = require_non_blank_string(
                garden_source,
                "gardenType",
                garden.get("gardenType"),
            )

            if garden_type not in GARDEN_TYPES:
                raise CatalogValidationError(
                    f"{garden_source}: unknown gardenType "
                    f"'{garden_type}'"
                )

            garden_types.append(garden_type)

        if building_type == "HOUSE":
            if (
                    len(garden_types) != 1
                    or garden_types[0] != "KITCHEN_GARDEN"
            ):
                raise CatalogValidationError(
                    f"{building_source}: HOUSE must have exactly "
                    f"one KITCHEN_GARDEN and no GARDEN or POOL"
                )

        if building_type == "FORTRESS":
            required_garden_types = {
                "KITCHEN_GARDEN",
                "GARDEN",
                "POOL",
            }

            if (
                    len(garden_types) != 3
                    or set(garden_types) != required_garden_types
            ):
                raise CatalogValidationError(
                    f"{building_source}: FORTRESS must have exactly "
                    f"one KITCHEN_GARDEN, one GARDEN and one POOL"
                )

    # Maps
    for map_item in catalog["maps"]:
        map_id = map_item["templateId"]
        map_source = f"Map '{map_id}'"

        require_non_blank_string(
            map_source,
            "name",
            map_item.get("name"),
        )

        completion_loot_bundle = map_item.get(
            "completionLootBundle"
        )

        if completion_loot_bundle is None:
            raise CatalogValidationError(
                f"{map_source}: completionLootBundle is required"
            )

        if "type" in map_item:
            raise CatalogValidationError(
                f"{map_source}: field 'type' is not allowed; "
                f"map state belongs to player data, not catalog"
            )

        validate_loot_bundle(
            source=f"{map_source}, completion loot",
            bundle=completion_loot_bundle,
            acquisition_source=EXPEDITION_REWARD,
            indexes=indexes,
        )

        if (
                "imageKey" not in map_item
                and "sourceImageUrl" not in map_item
        ):
            raise CatalogValidationError(
                f"{map_source}: map image is required"
            )

        require_required_reference(
            map_source,
            map_item.get("completionMedalTemplateId"),
            "medal",
            medal_ids,
        )

        location_slots = require_object_list(
            map_source,
            "locationSlots",
            map_item.get("locationSlots"),
        )

        enemy_slots = require_object_list(
            map_source,
            "enemySlots",
            map_item.get("enemySlots"),
        )

        fixed_location_ids = {
            slot.get("fixedLocationTemplateId")
            for slot in location_slots
            if slot.get("mode") == "FIXED"
            and slot.get("fixedLocationTemplateId") is not None
        }
        random_location_candidates: list[
            tuple[str, list[str]]
        ] = []

        for slot in enemy_slots:
            slot_source = (
                f"{map_source}, enemy slot "
                f"'{slot.get('slotId')}'"
            )

            require_coordinate(
                slot_source,
                "x",
                slot.get("x"),
            )

            require_coordinate(
                slot_source,
                "y",
                slot.get("y"),
            )

            required_tags = slot.get("requiredTags")
            required_tag_set: set[str] = set()

            if required_tags is not None:
                if not isinstance(required_tags, list):
                    raise CatalogValidationError(
                        f"{slot_source}: "
                        f"requiredTags must be an array or null"
                    )

                for index, tag in enumerate(required_tags):
                    tag = require_non_blank_string(
                        slot_source,
                        f"requiredTags[{index}]",
                        tag,
                    )

                    if tag in required_tag_set:
                        raise CatalogValidationError(
                            f"{slot_source}: duplicate required tag "
                            f"'{tag}'"
                        )

                    required_tag_set.add(tag)

            matching_enemy_exists = any(
                required_tag_set <= enemy_tags
                for enemy_tags in enemy_tag_sets
            )

            if not matching_enemy_exists:
                raise CatalogValidationError(
                    f"{slot_source}: no enemy matches "
                    f"the slot restrictions"
                )

        for slot in location_slots:
            slot_source = (
                f"{map_source}, location slot "
                f"'{slot.get('slotId')}'"
            )

            required_tags = slot.get("requiredTags")
            required_tag_set: set[str] = set()

            if required_tags is not None:
                if not isinstance(required_tags, list):
                    raise CatalogValidationError(
                        f"{slot_source}: "
                        f"requiredTags must be an array or null"
                    )

                for index, tag in enumerate(required_tags):
                    tag = require_non_blank_string(
                        slot_source,
                        f"requiredTags[{index}]",
                        tag,
                    )

                    if tag in required_tag_set:
                        raise CatalogValidationError(
                            f"{slot_source}: duplicate required tag "
                            f"'{tag}'"
                        )

                    required_tag_set.add(tag)

            require_coordinate(
                slot_source,
                "x",
                slot.get("x"),
            )

            require_coordinate(
                slot_source,
                "y",
                slot.get("y"),
            )

            mode = require_non_blank_string(
                slot_source,
                "mode",
                slot.get("mode"),
            )

            if mode not in LOCATION_SLOT_MODES:
                raise CatalogValidationError(
                    f"{slot_source}: unknown location slot mode "
                    f"'{mode}'"
                )

            allowed_types = slot.get("allowedTypes")

            if allowed_types is not None:
                if not isinstance(allowed_types, list):
                    raise CatalogValidationError(
                        f"{slot_source}: "
                        f"allowedTypes must be an array or null"
                    )

                if not allowed_types:
                    raise CatalogValidationError(
                        f"{slot_source}: "
                        f"allowedTypes must not be empty; "
                        f"omit the field if there is no restriction"
                    )

                seen_types: set[str] = set()

                for index, location_type in enumerate(allowed_types):
                    location_type = require_non_blank_string(
                        slot_source,
                        f"allowedTypes[{index}]",
                        location_type,
                    )

                    if location_type not in LOCATION_TYPES:
                        raise CatalogValidationError(
                            f"{slot_source}: unknown location type "
                            f"'{location_type}'"
                        )

                    if location_type in seen_types:
                        raise CatalogValidationError(
                            f"{slot_source}: duplicate location type "
                            f"'{location_type}'"
                        )

                    seen_types.add(location_type)

            if mode == "FIXED":
                require_required_reference(
                    slot_source,
                    slot.get("fixedLocationTemplateId"),
                    "location",
                    location_ids,
                )

                if allowed_types is not None:
                    raise CatalogValidationError(
                        f"{slot_source}: allowedTypes is allowed "
                        f"only for RANDOM mode"
                    )

                if required_tags is not None:
                    raise CatalogValidationError(
                        f"{slot_source}: requiredTags is allowed "
                        f"only for RANDOM mode"
                    )

            if mode == "RANDOM":
                if slot.get("fixedLocationTemplateId") is not None:
                    raise CatalogValidationError(
                        f"{slot_source}: fixedLocationTemplateId "
                        f"is allowed only for FIXED mode"
                    )

                matching_locations = [
                    location
                    for location in catalog["locations"]
                    if (
                            allowed_types is None
                            or location.get("type") in allowed_types
                    )
                    and required_tag_set <= set(
                        location.get("tags") or []
                    )
                ]

                if not matching_locations:
                    raise CatalogValidationError(
                        f"{slot_source}: no location matches "
                        f"the slot restrictions"
                    )

                available_location_ids = [
                    location["templateId"]
                    for location in matching_locations
                    if location["templateId"] not in fixed_location_ids
                ]

                if not available_location_ids:
                    raise CatalogValidationError(
                        f"{slot_source}: all matching locations are "
                        f"reserved by FIXED slots"
                    )

                random_location_candidates.append(
                    (
                        slot["slotId"],
                        available_location_ids,
                    )
                )

        require_complete_unique_location_assignment(
            map_source,
            random_location_candidates,
        )

    validate_unacquirable_location_map_reachability(catalog)

    # Medals
    for medal in catalog["medals"]:
        medal_id = medal["templateId"]
        medal_source = f"Medal '{medal_id}'"

        require_non_blank_string(
            medal_source,
            "title",
            medal.get("title"),
        )

        require_non_blank_string(
            medal_source,
            "description",
            medal.get("description"),
        )

        if (
                "imageKey" not in medal
                and "sourceImageUrl" not in medal
        ):
            raise CatalogValidationError(
                f"{medal_source}: medal image is required"
            )

    # Supplies
    for supply in catalog["supplies"]:
        supply_id = supply["templateId"]
        supply_source = f"Supply '{supply_id}'"

        require_non_blank_string(
            supply_source,
            "name",
            supply.get("name"),
        )

        require_non_blank_string(
            supply_source,
            "description",
            supply.get("description"),
        )

        if (
                "imageKey" not in supply
                and "sourceImageUrl" not in supply
        ):
            raise CatalogValidationError(
                f"{supply_source}: supply image is required"
            )

        effect_type = require_non_blank_string(
            supply_source,
            "effectType",
            supply.get("effectType"),
        )

        if effect_type not in EFFECT_TYPES:
            raise CatalogValidationError(
                f"{supply_source}: unknown effectType "
                f"'{effect_type}'"
            )

        require_integer(
            supply_source,
            "effectAmount",
            supply.get("effectAmount"),
        )

    # Plants
    for plant in catalog["plants"]:
        plant_source = f"Plant '{plant['templateId']}'"

        require_non_blank_string(
            plant_source,
            "name",
            plant.get("name"),
        )

        require_non_blank_string(
            plant_source,
            "description",
            plant.get("description"),
        )

        if (
                "imageKey" not in plant
                and "sourceImageUrl" not in plant
        ):
            raise CatalogValidationError(
                f"{plant_source}: plant image is required"
            )

        require_required_reference(
            plant_source,
            plant.get("supplyTemplateId"),
            "supply",
            supply_ids,
        )

        require_positive_integer(
            plant_source,
            "supplyAmount",
            plant.get("supplyAmount"),
        )

        require_positive_integer(
            plant_source,
            "seedAmount",
            plant.get("seedAmount"),
        )

    # Garden items
    for item in catalog["gardenItems"]:
        item_id = item["templateId"]
        item_source = f"Garden item '{item_id}'"

        require_non_blank_string(
            item_source,
            "name",
            item.get("name"),
        )

        require_non_blank_string(
            item_source,
            "description",
            item.get("description"),
        )

        if (
                "imageKey" not in item
                and "sourceImageUrl" not in item
        ):
            raise CatalogValidationError(
                f"{item_source}: garden item image is required"
            )

        if "price" in item:
            raise CatalogValidationError(
                f"{item_source}: field 'price' is not allowed; "
                f"garden items are placed for free"
            )

        require_required_reference(
            item_source,
            item.get("supplyTemplateId"),
            "supply",
            supply_ids,
        )

        require_positive_integer(
            item_source,
            "supplyAmount",
            item.get("supplyAmount"),
        )

        garden_type = require_non_blank_string(
            item_source,
            "gardenType",
            item.get("gardenType"),
        )

        if garden_type not in GARDEN_ITEM_GARDEN_TYPES:
            raise CatalogValidationError(
                f"{item_source}: gardenType must be "
                f"'GARDEN' or 'POOL'"
            )

        item_type = require_non_blank_string(
            item_source,
            "itemType",
            item.get("itemType"),
        )

        if item_type not in GARDEN_ITEM_TYPES:
            raise CatalogValidationError(
                f"{item_source}: unknown garden item type "
                f"'{item_type}'"
            )

    # Furniture
    for item in catalog["furniture"]:
        item_id = item["templateId"]
        item_source = f"Furniture '{item_id}'"

        require_non_blank_string(
            item_source,
            "name",
            item.get("name"),
        )

        if (
                "imageKey" not in item
                and "sourceImageUrl" not in item
        ):
            raise CatalogValidationError(
                f"{item_source}: furniture image is required"
            )

        require_non_negative_integer(
            item_source,
            "price",
            item.get("price"),
        )

        furniture_type = require_non_blank_string(
            item_source,
            "type",
            item.get("type"),
        )

        if furniture_type not in FURNITURE_TYPES:
            raise CatalogValidationError(
                f"{item_source}: unknown furniture type "
                f"'{furniture_type}'"
            )

        require_fraction(
            item_source,
            "width",
            item.get("width"),
        )

        require_fraction(
            item_source,
            "height",
            item.get("height"),
        )

    # Recipes
    for recipe in catalog["recipes"]:
        recipe_id = recipe["templateId"]
        recipe_source = f"Recipe '{recipe_id}'"

        require_non_blank_string(
            recipe_source,
            "description",
            recipe.get("description"),
        )

        require_required_reference(
            f"{recipe_source} result",
            recipe.get("resultSupplyTemplateId"),
            "supply",
            supply_ids,
        )

        ingredients = require_object_list(
            recipe_source,
            "ingredients",
            recipe.get("ingredients"),
        )

        for index, ingredient in enumerate(ingredients):
            ingredient_source = (
                f"{recipe_source}, ingredient at index {index}"
            )

            require_required_reference(
                ingredient_source,
                ingredient.get("supplyTemplateId"),
                "supply",
                supply_ids,
            )

            require_positive_integer(
                ingredient_source,
                "amount",
                ingredient.get("amount"),
            )

    # Locations -> quests
    for location in catalog["locations"]:
        location_id = location["templateId"]
        location_source = f"Location '{location_id}'"

        require_non_blank_string(
            location_source,
            "name",
            location.get("name"),
        )

        require_non_blank_string(
            location_source,
            "description",
            location.get("description"),
        )

        if (
                "imageKey" not in location
                and "sourceImageUrl" not in location
        ):
            raise CatalogValidationError(
                f"{location_source}: location image is required"
            )

        location_type = require_non_blank_string(
            location_source,
            "type",
            location.get("type"),
        )

        if location_type not in LOCATION_TYPES:
            raise CatalogValidationError(
                f"{location_source}: unknown location type "
                f"'{location_type}'"
            )

        build_price = location.get("buildPrice")

        if build_price is not None:
            require_non_negative_integer(
                location_source,
                "buildPrice",
                build_price,
            )

        allowed_sources = location.get(
            "allowedAcquisitionSources"
        )

        if build_price is None:
            if allowed_sources != []:
                raise CatalogValidationError(
                    f"{location_source}: location without "
                    f"buildPrice cannot be acquired separately; "
                    f"allowedAcquisitionSources must be an empty array"
                )

        tags = location.get("tags")

        if tags is not None:
            if not isinstance(tags, list):
                raise CatalogValidationError(
                    f"{location_source}: tags must be an array or null"
                )

            seen_tags: set[str] = set()

            for index, tag in enumerate(tags):
                tag = require_non_blank_string(
                    location_source,
                    f"tags[{index}]",
                    tag,
                )

                if tag in seen_tags:
                    raise CatalogValidationError(
                        f"{location_source}: duplicate tag '{tag}'"
                    )

                seen_tags.add(tag)

        scenes = require_object_list(
            location_source,
            "scenes",
            location.get("scenes"),
        )

        scene_numbers: set[int] = set()

        for scene in scenes:
            scene_source = (
                f"{location_source}, scene "
                f"'{scene.get('templateId')}'"
            )

            require_non_blank_string(
                scene_source,
                "name",
                scene.get("name"),
            )

            require_non_blank_string(
                scene_source,
                "description",
                scene.get("description"),
            )

            if (
                    "imageKey" not in scene
                    and "sourceImageUrl" not in scene
            ):
                raise CatalogValidationError(
                    f"{scene_source}: scene image is required"
                )

            quest_template_id = scene.get("questTemplateId")

            require_reference(
                scene_source,
                quest_template_id,
                "quest",
                quest_ids,
            )

            scene_number = require_positive_integer(
                scene_source,
                "sceneNumber",
                scene.get("sceneNumber"),
            )

            if scene_number in scene_numbers:
                raise CatalogValidationError(
                    f"{location_source}: duplicate sceneNumber "
                    f"{scene_number}"
                )

            scene_numbers.add(scene_number)

            quest_button_text = scene.get("questButtonText")

            if (
                    quest_button_text is not None
                    and quest_template_id is None
            ):
                raise CatalogValidationError(
                    f"{scene_source}: "
                    f"questButtonText requires questTemplateId"
                )

            if quest_button_text is not None:

                require_non_blank_string(
                    scene_source,
                    "questButtonText",
                    quest_button_text,
                )

    # Quest pages
    for quest in catalog["quests"]:
        quest_id = quest["templateId"]
        quest_source = f"Quest '{quest_id}'"

        require_non_blank_string(
            quest_source,
            "title",
            quest.get("title"),
        )

        pages = require_object_list(
            quest_source,
            "pages",
            quest.get("pages"),
        )

        page_numbers: set[int] = set()
        ending_ids: set[str] = set()

        # Граф переходов:
        # номер страницы -> номера страниц, на которые она ведёт.
        adjacency: dict[int, set[int]] = {}

        # Номера конечных страниц.
        ending_pages: set[int] = set()

        # Сначала собираем и проверяем номера всех страниц.
        for index, page in enumerate(pages):
            number = require_integer(
                f"{quest_source}, page at index {index}",
                "number",
                page.get("number"),
            )

            if number in page_numbers:
                raise CatalogValidationError(
                    f"{quest_source}: duplicate "
                    f"page number {number}"
                )

            page_numbers.add(number)
            adjacency[number] = set()

        start_page = require_integer(
            quest_source,
            "startPageNumber",
            quest.get("startPageNumber"),
        )

        if start_page not in page_numbers:
            raise CatalogValidationError(
                f"{quest_source}: startPageNumber "
                f"{start_page} does not exist"
            )

        # Проверяем содержимое страниц и строим граф переходов.
        for page in pages:
            page_number = page["number"]
            page_source = f"{quest_source}, page {page_number}"

            require_non_blank_string(
                page_source,
                "name",
                page.get("name"),
            )

            require_non_blank_string(
                page_source,
                "description",
                page.get("description"),
            )

            options = require_object_list(
                page_source,
                "options",
                page.get("options"),
            )

            loot_bundle = page.get("lootBundle")
            ending_id = page.get("endingId")
            loot_button_text = page.get("lootButtonText")

            if ending_id is not None:
                ending_id = require_non_blank_string(
                    f"{quest_source}, page {page_number}",
                    "endingId",
                    ending_id,
                )

                if ending_id in ending_ids:
                    raise CatalogValidationError(
                        f"{quest_source}: duplicate endingId "
                        f"'{ending_id}'"
                    )

                ending_ids.add(ending_id)
                ending_pages.add(page_number)

            # Конечная страница не должна иметь вариантов продолжения.
            if ending_id is not None and options:
                raise CatalogValidationError(
                    f"{quest_source}, page {page_number}: "
                    f"ending page must not have options"
                )

            # Неконечная страница должна куда-нибудь вести.
            if ending_id is None and not options:
                raise CatalogValidationError(
                    f"{quest_source}, page {page_number}: "
                    f"non-ending page must have at least one option"
                )

            if loot_bundle is not None:
                if (
                        not isinstance(ending_id, str)
                        or not ending_id.strip()
                ):
                    raise CatalogValidationError(
                        f"{quest_source}, page {page_number}: "
                        f"lootBundle is allowed only on a page "
                        f"with endingId"
                    )

                validate_loot_bundle(
                    source=(
                        f"{quest_source}, page "
                        f"{page_number}, loot"
                    ),
                    bundle=loot_bundle,
                    acquisition_source=QUEST_REWARD,
                    indexes=indexes,
                )

            if (
                    loot_button_text is not None
                    and loot_bundle is None
            ):
                raise CatalogValidationError(
                    f"{quest_source}, page {page_number}: "
                    f"lootButtonText requires lootBundle"
                )

            if loot_button_text is not None:
                require_non_blank_string(
                    page_source,
                    "lootButtonText",
                    loot_button_text,
                )

            for option_index, option in enumerate(options):
                option_source = (
                    f"{quest_source}, page {page_number}, "
                    f"option at index {option_index}"
                )

                require_non_blank_string(
                    option_source,
                    "description",
                    option.get("description"),
                )

                target = require_integer(
                    option_source,
                    "targetPageNumber",
                    option.get("targetPageNumber"),
                )

                if target not in page_numbers:
                    raise CatalogValidationError(
                        f"{quest_source}, page "
                        f"{page_number}: target page "
                        f"{target} does not exist"
                    )

                adjacency[page_number].add(target)

        # У квеста должна быть хотя бы одна концовка.
        if not ending_pages:
            raise CatalogValidationError(
                f"{quest_source}: quest has no ending pages"
            )

        # Проверяем, что все страницы достижимы
        # от startPageNumber.
        reachable: set[int] = set()
        stack = [start_page]

        while stack:
            page_number = stack.pop()

            if page_number in reachable:
                continue

            reachable.add(page_number)
            stack.extend(adjacency[page_number])

        unreachable = page_numbers - reachable

        if unreachable:
            raise CatalogValidationError(
                f"{quest_source}: unreachable page(s) from "
                f"startPageNumber {start_page}: "
                f"{sorted(unreachable)}"
            )

        # Строим обратный граф:
        # страница -> страницы, которые ведут на неё.
        reverse_adjacency: dict[int, set[int]] = {
            page_number: set()
            for page_number in page_numbers
        }

        for source_page, targets in adjacency.items():
            for target_page in targets:
                reverse_adjacency[target_page].add(
                    source_page
                )

        # Идём назад от всех концовок.
        # Так получаем все страницы, из которых
        # существует хотя бы один путь к концовке.
        can_reach_ending: set[int] = set()
        stack = list(ending_pages)

        while stack:
            page_number = stack.pop()

            if page_number in can_reach_ending:
                continue

            can_reach_ending.add(page_number)
            stack.extend(
                reverse_adjacency[page_number]
            )

        trapped_pages = reachable - can_reach_ending

        if trapped_pages:
            raise CatalogValidationError(
                f"{quest_source}: page(s) cannot reach "
                f"any ending: {sorted(trapped_pages)}"
            )

    # Animals
    for animal in catalog["animals"]:
        animal_id = animal["templateId"]
        animal_source = f"Animal '{animal_id}'"

        require_non_blank_string(
            animal_source,
            "kind",
            animal.get("kind"),
        )

        require_non_blank_string(
            animal_source,
            "initialDisplayName",
            animal.get("initialDisplayName"),
        )


def validate_merchants(
        merchants: list[dict[str, Any]],
        require_image_keys: bool,
) -> None:
    """Validate localized merchant catalog entries and their shop policy."""
    for merchant in merchants:
        merchant_id = merchant["templateId"]
        source = f"Merchant '{merchant_id}'"

        require_non_blank_string(source, "name", merchant.get("name"))
        require_non_blank_string(source, "description", merchant.get("description"))
        require_non_blank_string(
            source,
            "previewDescription",
            merchant.get("previewDescription"),
        )

        if require_image_keys and "imageKey" not in merchant:
            raise CatalogValidationError(
                f"{source}: merchant image is required for strict validation"
            )

        product_types = merchant.get("availableProductTypes")
        if product_types is not None:
            if not isinstance(product_types, list):
                raise CatalogValidationError(
                    f"{source}: availableProductTypes must be an array or null"
                )
            if not product_types:
                raise CatalogValidationError(
                    f"{source}: availableProductTypes must not be empty; "
                    "omit it or set it to null to allow all product types"
                )

            seen_types: set[str] = set()
            for index, product_type in enumerate(product_types):
                product_type = require_non_blank_string(
                    source,
                    f"availableProductTypes[{index}]",
                    product_type,
                )
                if product_type not in MERCHANT_PRODUCT_TYPES:
                    raise CatalogValidationError(
                        f"{source}: unknown available product type "
                        f"'{product_type}' at index {index}"
                    )
                if product_type in seen_types:
                    raise CatalogValidationError(
                        f"{source}: duplicate available product type "
                        f"'{product_type}'"
                    )
                seen_types.add(product_type)

        price_policy = merchant.get("pricePolicy")
        if not isinstance(price_policy, dict):
            raise CatalogValidationError(
                f"{source}: pricePolicy must be an object"
            )
        require_non_negative_integer(
            f"{source} pricePolicy",
            "firstPrice",
            price_policy.get("firstPrice"),
        )
        require_non_negative_integer(
            f"{source} pricePolicy",
            "increasePerPurchase",
            price_policy.get("increasePerPurchase"),
        )


def build_catalog(
        catalog_root: Path,
        version: str,
        locale: str,
        commit_sha: str,
        require_image_keys: bool,
        validate_remote_images: bool = False,
        image_base_url: str | None = None,
        furniture_aspect_ratio_tolerance: float = (
            DEFAULT_FURNITURE_ASPECT_RATIO_TOLERANCE
        ),
) -> dict[str, Any]:
    normalized_locale = normalize_locale(locale)
    validate_version_locale(version, normalized_locale)

    catalog: dict[
        str,
        list[dict[str, Any]],
    ] = {}

    for (
            category_name,
            directory_name,
    ) in CATEGORY_DIRS.items():
        catalog[category_name] = load_category(
            catalog_root,
            directory_name,
        )

    validate_catalog(
        catalog,
        require_image_keys=require_image_keys,
    )

    if validate_remote_images:
        if not require_image_keys:
            raise CatalogValidationError(
                "S3 image validation requires --require-image-keys"
            )

        if image_base_url is None or not image_base_url.strip():
            raise CatalogValidationError(
                "S3 image validation requires --image-base-url"
            )

        validate_s3_images(
            catalog,
            image_base_url=image_base_url,
            furniture_aspect_ratio_tolerance=(
                furniture_aspect_ratio_tolerance
            ),
        )

    # Хешируется только фактическое содержимое каталога.
    # Форматирование JSON и порядок полей на хеш не влияют.
    canonical_catalog = json.dumps(
        catalog,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")

    content_hash = hashlib.sha256(
        canonical_catalog
    ).hexdigest()

    return {
        "version": version,
        "locale": normalized_locale,
        "schemaVersion": CATALOG_SCHEMA_VERSION,
        "commitSha": commit_sha,
        "contentHash": content_hash,
        "catalog": catalog,
    }


def main() -> int:
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--catalog-dir",
        default="catalog",
    )

    parser.add_argument(
        "--output",
        default="build/catalog-release.json",
    )

    parser.add_argument(
        "--version",
        required=True,
    )

    parser.add_argument(
        "--locale",
        required=True,
        help=(
            "Catalog locale, for example ru or en. "
            "Release versions must use the same locale: "
            "catalog-<locale>-vX.Y.Z"
        ),
    )

    parser.add_argument(
        "--commit-sha",
        required=True,
    )

    parser.add_argument(
        "--require-image-keys",
        action="store_true",
        help=(
            "Reject sourceImageUrl and require final imageKey "
            "for every image reference found in the catalog"
        ),
    )

    parser.add_argument(
        "--validate-s3-images",
        action="store_true",
        help=(
            "Check that every imageKey exists at --image-base-url, "
            "has the expected image Content-Type, and that furniture "
            "image proportions match catalog width/height"
        ),
    )

    parser.add_argument(
        "--image-base-url",
        help=(
            "Public base URL used to resolve imageKey values, for "
            "example https://s3.regru.cloud/owlgame/"
        ),
    )

    parser.add_argument(
        "--furniture-aspect-ratio-tolerance",
        type=float,
        default=DEFAULT_FURNITURE_ASPECT_RATIO_TOLERANCE,
        help=(
            "Maximum relative difference between furniture width/height "
            "and image pixel proportions (default: 0.05, or 5%%)"
        ),
    )

    args = parser.parse_args()

    try:
        result = build_catalog(
            catalog_root=Path(
                args.catalog_dir
            ),
            version=args.version,
            locale=args.locale,
            commit_sha=args.commit_sha,
            require_image_keys=args.require_image_keys,
            validate_remote_images=args.validate_s3_images,
            image_base_url=args.image_base_url,
            furniture_aspect_ratio_tolerance=(
                args.furniture_aspect_ratio_tolerance
            ),
        )

        output = Path(args.output)
        output.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        with output.open(
                "w",
                encoding="utf-8",
        ) as file:
            json.dump(
                result,
                file,
                ensure_ascii=False,
                indent=2,
            )

        print(
            f"Catalog release built: {output}"
        )
        print(
            f"Version: {result['version']}"
        )
        print(
            f"Locale: {result['locale']}"
        )
        print(
            f"Commit: {result['commitSha']}"
        )
        print(
            f"Content hash: "
            f"{result['contentHash']}"
        )

        for (
                category,
                values,
        ) in result["catalog"].items():
            print(
                f"  {category}: {len(values)}"
            )

        return 0

    except CatalogValidationError as exc:
        print(
            f"CATALOG VALIDATION ERROR: {exc}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
