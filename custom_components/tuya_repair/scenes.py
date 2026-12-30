"""Keeps Smart Life scenes and automations pointing at devices that exist.

A scene that uses a removed device keeps naming the device's old ID. A repair
replaces it with the ID the device has now. If Tuya dropped the device's parts
from the scene, they come from the copy saved while the device was working.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from .cloud import AUTOMATION, SCENE, CloudError, SignedOutError, TuyaCloud

VERIFY_DELAY = 3
LISTS = ("conditions", "statusConditions", "actions")
DEVICE_CONDITIONS = (1, 7, 13, 30)  # entityType: status, motion, over time, structured
DEVICE_ACTIONS = ("dpIssue", "toggle", "dpStep", "irIssue", "irIssueVii", "energyDpIssue")
type Rule = dict[str, Any]


def _parts(rule: Rule) -> list[dict[str, Any]]:
    return [item for key in LISTS for item in rule.get(key) or []]


def ids_in(rule: Rule) -> set[Any]:
    """Everything a scene refers to: devices, but also timers, groups and other scenes."""
    return {item.get("entityId") for item in _parts(rule)}


def marked_removed(rule: Rule) -> dict[str, bool]:
    """The devices for which Tuya says whether they were removed."""
    return {i["entityId"]: bool(i["devDelMark"]) for i in _parts(rule) if i.get("devDelMark") is not None}


def details(rule: Rule) -> dict[str, tuple[str, str]]:
    """The name and product ID of each device, where the scene has them."""
    found: dict[str, tuple[str, str]] = {}
    for item in _parts(rule):
        name, product_id = found.get(item.get("entityId", ""), ("", ""))
        found[item.get("entityId", "")] = (
            name or str(item.get("entityName") or ""),
            product_id or str(item.get("productId") or ""),
        )
    return found


def device_codes(rule: Rule) -> dict[str, set[str]]:
    """The devices a scene uses, with the functions it uses of each."""
    found: dict[str, set[str]] = {}
    for item in _parts(rule):
        codes: set[str] = set()
        if "actionExecutor" in item:
            ours = item["actionExecutor"] in DEVICE_ACTIONS
            codes = {str(k) for k in item.get("executorProperty") or {} if str(k).isdigit()}
        else:
            ours = item.get("entityType") in DEVICE_CONDITIONS
            codes = {k for k in str(item.get("entitySubIds") or "").split(",") if k.isdigit()}
        if item.get("entityId") and (ours or item.get("devDelMark")):
            found.setdefault(item["entityId"], set()).update(codes)
    return found


def with_id(rule: Rule, old_id: str, new_id: str) -> Rule:
    """A copy that uses the device's new ID, as if it was taken out and put in again."""
    copy: Rule = {**rule}
    for key in LISTS:
        if rule.get(key):
            copy[key] = [_moved(i, old_id, new_id) if i.get("entityId") == old_id else i for i in rule[key]]
    return copy


def _moved(item: dict[str, Any], old_id: str, new_id: str) -> dict[str, Any]:
    part = json.loads(json.dumps(item).replace(old_id, new_id))
    if old_id != new_id or part.get("devDelMark"):
        part.pop("id", None)
    if "devDelMark" in part:
        part["devDelMark"] = False
    return part


def _without(rule: Rule, device_ids: set[str]) -> str:
    """What the owner chose in a scene, apart from this device."""
    kept = {
        key: [
            [i.get(k) for k in ("entityId", "expr", "actionExecutor", "executorProperty")]
            for i in rule.get(key) or []
            if i.get("entityId") not in device_ids
        ]
        for key in LISTS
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
    existing = {str(item["id"]) for item in await cloud.scene_list()} if rules else set()
    problem: str | None
    for rule in rules:
        name = rule.get("name") or rule["id"]
        try:
            if rule["id"] not in existing:
                problem = "no longer exists"
            elif not _wrong(await cloud.scene(rule), with_id(rule, old_id, new_id)):
                continue
            elif not (problem := await _repair(cloud, rule, old_id, new_id)):
                off = rule["ruleGenre"] == AUTOMATION and not rule.get("enabled")
                repaired.append(f"“{name}”" + (" (switched off)" if off else ""))
        except SignedOutError:
            raise
        except CloudError as err:
            again.append(rule)
            problem = f"could not be repaired yet: {err}"
        if problem:
            problems.append(f"Routine “{name}” {problem}.")
    return repaired, problems, again


async def _repair(cloud: TuyaCloud, rule: Rule, old_id: str, new_id: str) -> str | None:
    wanted = with_id(rule, old_id, new_id)
    current = await cloud.scene(rule)
    if _without(current, {old_id, new_id}) != _without(rule, {old_id, new_id}):
        # Edited since it was saved. Swapping the ID in it as it is now is still safe.
        if old_id not in ids_in(current):
            return "was edited and no longer uses the device, so it was not changed"
        wanted = with_id({**current, "enabled": rule.get("enabled")}, old_id, new_id)
    # Sent even if only its status is off, since saving it again may be what revives it.
    await cloud.save_scene(wanted)
    after = await cloud.scene(rule)
    if wanted["ruleGenre"] == AUTOMATION and bool(after.get("enabled")) != bool(wanted.get("enabled")):
        # Back to how it was while the device worked, so one that was off stays off.
        await cloud.set_scene_enabled(wanted, bool(wanted.get("enabled")))
        after = await cloud.scene(rule)
    if _wrong(after, wanted):
        await asyncio.sleep(VERIFY_DELAY)
        after = await cloud.scene(rule)
    return _wrong(after, wanted)


def _wrong(rule: Rule, wanted: Rule) -> str | None:
    ids, wanted_ids = ([i.get("entityId") for i in _parts(r)] for r in (rule, wanted))
    if ids != wanted_ids:
        return "did not save correctly. Check it in Smart Life"
    marks, wanted_marks = marked_removed(rule), marked_removed(wanted)
    if [i for i, removed in marks.items() if removed and not wanted_marks.get(i)]:
        return "still shows the device as removed. Check it in Smart Life"
    # Tap-to-run scenes can't be switched on or off.
    if wanted["ruleGenre"] == AUTOMATION and bool(rule.get("enabled")) != bool(wanted.get("enabled")):
        return "has the device again, but is switched " + ("on" if rule.get("enabled") else "off")
    return None


async def async_test_scenes(cloud: TuyaCloud, rules: list[Rule], device_ids: set[str]) -> str:
    """Check that Tuya accepts these changes, using a scene that never runs by itself."""
    found = next(
        (
            (rule, action)
            for rule in rules
            for action in rule["actions"]
            if action.get("entityId") in device_ids and action.get("actionExecutor") == "dpIssue"
        ),
        None,
    )
    if found is None:
        return "No routine controls a device on your account, so there is nothing to test."
    rule, action = found
    draft = {
        **{k: rule.get(k) for k in ("gid", "coverIcon", "displayColor", "matchType", "subMatchType")},
        "name": "Tuya Repair test",
        "ruleGenre": SCENE,
        "enabled": True,
        "stickyOnTop": False,
        "scenarioRule": True,
        "background": "",
        "conditions": [],
        "statusConditions": [],
        "preConditions": [],
        "actions": [{k: v for k, v in action.items() if k not in ("id", "ruleId")}],
    }
    rule_id = await cloud.save_scene(draft)
    try:
        changed = {**draft, "id": rule_id, "name": "Tuya Repair test 2"}
        await cloud.save_scene(changed)
        after = await cloud.scene(changed)
    finally:
        await cloud.delete_scene(rule["gid"], rule_id)
    if _without(after, set()) != _without(changed, set()):
        return "Test failed: the scene did not save correctly."
    return "Test passed: routines can be repaired."
