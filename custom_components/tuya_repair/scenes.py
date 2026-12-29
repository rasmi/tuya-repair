"""Keeps Smart Life scenes and automations pointing at devices that exist.

A scene that uses a removed device keeps naming the device's old ID. A repair
replaces it with the ID the device has now. If Tuya dropped the device's parts
from the scene, they come from the copy saved while the device was working.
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


def ids_in(rule: Rule) -> set[Any]:
    """Everything a scene refers to: devices, but also timers, groups and other scenes."""
    return {item.get("entity_id") for item in _parts(rule)}


def device_codes(rule: Rule) -> dict[str, set[str]]:
    """The devices a scene uses, with the functions it uses of each."""
    found: dict[str, set[str]] = {}
    for item in rule.get("conditions") or []:
        if item.get("entity_type") == "device_report":
            found.setdefault(item["entity_id"], set()).add(
                str((item.get("expr") or {}).get("status_code", ""))
            )
    for item in rule.get("actions") or []:
        if item.get("action_executor") == "device_issue":
            code = str((item.get("executor_property") or {}).get("function_code", ""))
            found.setdefault(item["entity_id"], set()).add(code)
    return {device_id: codes - {""} for device_id, codes in found.items()}


def revived(rule: Rule) -> Rule:
    """How a broken scene should be once repaired, when no earlier copy exists.

    Off stays off. Anything else that isn't plainly on is Tuya's word for broken.
    """
    if rule.get("type") == "automation" and rule.get("status") not in ("enable", "disable"):
        return {**rule, "status": "enable"}
    return rule


def with_id(rule: Rule, old_id: str, new_id: str) -> Rule:
    """A copy that uses the device's new ID."""
    copy = json.loads(json.dumps(rule))
    for item in _parts(copy):
        if item.get("entity_id") == old_id:
            item["entity_id"] = new_id
    return copy


def _without(rule: Rule, device_ids: set[str]) -> str:
    """What the owner chose in a scene, apart from this device."""
    kept = {
        key: [i for i in rule.get(key) or [] if i.get("entity_id") not in device_ids]
        for key in ("conditions", "actions")
    }
    return json.dumps({"name": rule.get("name"), **kept}, sort_keys=True)


async def async_repair_scenes(
    cloud: TuyaCloud, rules: list[Rule], old_id: str, new_id: str
) -> tuple[list[str], list[str], list[Rule]]:
    """Put the device back into its scenes.

    A scene that the owner deleted stays deleted, because a wrong guess here
    could mean extra or missed meals. Returns the names of repaired
    scenes, problems, and the scenes to try again later because Tuya did not
    answer properly.
    """
    repaired: list[str] = []
    problems: list[str] = []
    again: list[Rule] = []
    existing = {item["id"] for item in await cloud.scene_list()} if rules else set()
    problem: str | None
    for rule in rules:
        name = rule.get("name") or rule["id"]
        try:
            if rule["id"] not in existing:
                problem = "no longer exists"
            elif not _wrong(await cloud.scene(rule["id"]), with_id(rule, old_id, new_id)):
                continue
            elif not (problem := await _repair(cloud, rule, old_id, new_id)):
                repaired.append(name)
        except CloudError as err:
            again.append(rule)
            problem = f"could not be repaired yet: {err}"
        if problem:
            problems.append(f"Routine “{name}” {problem}.")
    return repaired, problems, again


async def _repair(cloud: TuyaCloud, rule: Rule, old_id: str, new_id: str) -> str | None:
    wanted = with_id(rule, old_id, new_id)
    current = await cloud.scene(rule["id"])
    if _without(current, {old_id, new_id}) != _without(rule, {old_id, new_id}):
        # Edited since it was saved. Swapping the ID in it as it is now is still safe.
        if old_id not in ids_in(current):
            return "was edited and no longer uses the device, so it was not changed"
        wanted = with_id(revived(current), old_id, new_id)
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
        return "did not save correctly. Check it in Smart Life"
    # Tap-to-run scenes can't be switched on or off.
    if wanted.get("type") == "automation" and rule.get("status") != wanted.get("status"):
        return f"has the device again, but is “{rule.get('status')}” instead of “{wanted.get('status')}”"
    return None


async def async_test_scenes(cloud: TuyaCloud, rules: list[Rule], device_ids: set[str]) -> str:
    """Prove that Tuya accepts these changes, using a scene that never runs by itself."""
    found = next(
        (
            (rule, action)
            for rule in rules
            for action in rule.get("actions") or []
            if action.get("entity_id") in device_ids and action.get("action_executor") == "device_issue"
        ),
        None,
    )
    if found is None:
        return "No routine controls a device on your account, so there is nothing to test."
    rule, action = found
    draft = {
        "space_id": rule["space_id"],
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
        await cloud.delete_scene(rule["space_id"], rule_id)
    if after.get("name") != changed["name"] or _without(after, set()) != _without(changed, set()):
        return "Test failed: the scene did not save correctly."
    return "Test passed: routines can be repaired."
