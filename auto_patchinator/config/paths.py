"""Where the tool looks for its inputs when no path is given: the inventory and the wave
plans. Paths are relative to the current directory, i.e. the repository root the tool is
run from (the CLI and the GUI both expect that). Public: also used by the tools in
SKY/tools (btool, nodefs, captain_switch)."""
from __future__ import annotations

from pathlib import Path

from auto_patchinator.errors import UserFacingError

DEFAULT_INVENTORY_PATH = "inventory/hosts.yaml"
PLANS_DIR = "plans"


def resolve_inventory_path(explicit: str | None = None) -> str:
    """The inventory to load: `explicit` if given, else DEFAULT_INVENTORY_PATH. Raises
    UserFacingError when the file is not there."""
    path = explicit or DEFAULT_INVENTORY_PATH
    if Path(path).exists():
        return path
    if explicit:
        raise UserFacingError(f"Inventory file not found: {path}")
    raise UserFacingError(
        f"No inventory given and the default '{DEFAULT_INVENTORY_PATH}' does not exist. It is "
        "tracked in git and should already be there: run the tool from the repository root, "
        "or pass --inventory explicitly."
    )


def discover_plans() -> list[Path]:
    """Wave Excel files (.xlsx), most recently modified first: PLANS_DIR if it holds any,
    otherwise the current directory."""
    for directory in (Path(PLANS_DIR), Path(".")):
        if directory.is_dir():
            candidates = sorted(directory.glob("*.xlsx"), key=lambda p: p.stat().st_mtime, reverse=True)
            if candidates:
                return candidates
    return []
