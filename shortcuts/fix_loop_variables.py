"""Correct Cherri 2.3's separate counters to Apple's shared loop depth.

Apple names Repeat Item/Index using all enclosing repeat actions. Cherri counts
repeat.each and repeat.count separately, so a foreach inside a polling loop
silently references an empty Repeat Item instead of Repeat Item 2.
"""

import plistlib
import re
import sys
from pathlib import Path


def fix_loop_variables(workflow: dict) -> None:
    loops: list[str] = []

    def visit(value: object) -> None:
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            name = value.get("VariableName")
            if value.get("Type") == "Variable" and isinstance(name, str):
                match = re.fullmatch(r"Repeat (Item|Index)(?: (\d+))?", name)
                if match:
                    kind = "each" if match[1] == "Item" else "count"
                    depths = [i + 1 for i, loop in enumerate(loops) if loop == kind]
                    index = int(match[2] or 1) - 1
                    if index >= len(depths):
                        raise ValueError(f"Unbound loop variable: {name}")
                    depth = depths[index]
                    value["VariableName"] = f"Repeat {match[1]}" + (
                        f" {depth}" if depth > 1 else ""
                    )
            for item in value.values():
                visit(item)

    for action in workflow["WFWorkflowActions"]:
        identifier = action["WFWorkflowActionIdentifier"]
        params = action.get("WFWorkflowActionParameters", {})
        kind = identifier.removeprefix("is.workflow.actions.repeat.")
        is_loop = kind in {"count", "each"}
        mode = params.get("WFControlFlowMode")
        if is_loop and mode == 0:
            loops.append(kind)
        visit(params)
        if is_loop and mode == 2 and (not loops or loops.pop() != kind):
            raise ValueError("Unbalanced repeat actions")
    if loops:
        raise ValueError("Unclosed repeat actions")


if __name__ == "__main__":
    path = Path(sys.argv[1])
    workflow = plistlib.loads(path.read_bytes())
    fix_loop_variables(workflow)
    path.write_bytes(plistlib.dumps(workflow))
