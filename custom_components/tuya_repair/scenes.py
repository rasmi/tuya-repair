"""Remembers the Smart Life routines a device is in, and puts it back into them.

When a device is removed, its routines stay but become inactive, still naming
the removed device. Taking that out and adding the device again fixes them,
which is one change here: the old ID becomes the new one. Tuya's help pages say
the device's parts are deleted instead, so routines that lost them are handled
too, from the copy saved while the device was working.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from .cloud import CloudError, TuyaCloud

VERIFY_DELAY = 3
type Rule = dict[str, Any]


def _parts(rule: Rule) -> list[dict[str, Any]]:
    return [*(rule.get("conditions") or []), *(rule.get("actions") or [])]


def with_id(rule: Rule, old_id: str, new_id: str) -> Rule:
    """A copy that uses the device's new ID."""
    copy = json.loads(json.dumps(rule))
    for item in _parts(copy):
        if item.get("entity_id") == old_id:
            item["entity_id"] = new_id
    return copy


def _without(rule: Rule, device_ids: set[str]) -> str:
    """What the owner chose in a routine, apart from this device."""
    kept = {
        key: [i for i in rule.get(key) or [] if i.get("entity_id") not in device_ids]
        for key in ("conditions", "actions")
    }
    return json.dumps({"name": rule.get("name"), **kept}, sort_keys=True)


def scenes_using(rules: list[Rule], device_id: str) -> list[Rule]:
    """The routines worth remembering."""
    return [rule for rule in rules if any(i.get("entity_id") == device_id for i in _parts(rule))]


async def async_repair_scenes(
    cloud: TuyaCloud, home_id: str, rules: list[Rule], old_id: str, new_id: str
) -> tuple[list[str], list[Rule]]:
    """Put the device back into its routines.

    A routine that the owner edited or deleted is left alone, because a wrong
    guess here could mean extra or missed meals. Returns problems, and the
    routines to try again later because Tuya did not answer properly.
    """
    problems: list[str] = []
    again: list[Rule] = []
    existing = {item["id"] for item in await cloud.scene_list(home_id)}
    for rule in rules:
        try:
            if rule["id"] in existing:
                problem = await _repair(cloud, rule, old_id, new_id)
            else:
                problem = "no longer exists, so it was not recreated"
        except CloudError as err:
            again.append(rule)
            problem = f"could not be repaired yet: {err}"
        if problem:
            problems.append(f"Smart Life routine “{rule.get('name') or rule['id']}” {problem}.")
    return problems, again


async def _repair(cloud: TuyaCloud, rule: Rule, old_id: str, new_id: str) -> str | None:
    wanted = with_id(rule, old_id, new_id)
    current = await cloud.scene(rule["id"])
    if not _wrong(current, wanted):
        return None
    if _without(current, {old_id, new_id}) != _without(rule, {old_id, new_id}):
        return "was changed after it was saved, so it was left alone. Please check it"
    # Sent even if only its status is off, since saving it again may be what revives it.
    await cloud.update_scene(wanted)
    after = await cloud.scene(rule["id"])
    if wanted.get("type") == "automation" and after.get("status") != wanted.get("status"):
        # Back to how it was while the device worked, so one that was off stays off.
        await cloud.set_scene_enabled(wanted, wanted.get("status") == "enable")
        after = await cloud.scene(rule["id"])
    if _wrong(after, wanted):
        await asyncio.sleep(VERIFY_DELAY)
        after = await cloud.scene(rule["id"])
    return _wrong(after, wanted)


def _wrong(rule: Rule, wanted: Rule) -> str | None:
    ids, wanted_ids = ([i.get("entity_id") for i in _parts(r)] for r in (rule, wanted))
    if ids != wanted_ids:
        return "was sent to Tuya, but does not look right afterwards. Please check it"
    if rule.get("status") != wanted.get("status"):
        return f"has the device again, but is “{rule.get('status')}” instead of “{wanted.get('status')}”"
    return None


async def async_test_scenes(cloud: TuyaCloud, home_id: str, rules: list[Rule], device_id: str) -> str:
    """Prove that Tuya accepts these changes, using a scene that never runs by itself."""
    action = next((a for r in rules for a in r.get("actions") or [] if a.get("entity_id") == device_id), None)
    if action is None:
        return "No Smart Life routine with this device as an action was found, so there is nothing to test."
    draft = {
        "space_id": home_id,
        "name": "Tuya Repair test",
        "type": "scene",
        "decision_expr": "and",
        "actions": [action],
    }
    rule_id = await cloud.create_scene(draft)
    try:
        changed = {**draft, "id": rule_id, "name": "Tuya Repair test 2"}
        await cloud.update_scene(changed)
        after = await cloud.scene(rule_id)
    finally:
        await cloud.delete_scene(home_id, rule_id)
    if after.get("name") != changed["name"] or _without(after, set()) != _without(changed, set()):
        return "The test scene was accepted, but came back different from what was sent."
    names = ", ".join(f"“{r.get('name')}”" for r in rules)
    return f"Tuya accepts scene changes on this account. Saved routines: {names}."
