import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "shortcut_loops", Path(__file__).parents[1] / "shortcuts" / "fix_loop_variables.py"
)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def loop(kind, mode):
    return {
        "WFWorkflowActionIdentifier": f"is.workflow.actions.repeat.{kind}",
        "WFWorkflowActionParameters": {"WFControlFlowMode": mode},
    }


def reference(name):
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.setvariable",
        "WFWorkflowActionParameters": {
            "WFInput": {"Value": {"Type": "Variable", "VariableName": name}}
        },
    }


def name(action):
    return action["WFWorkflowActionParameters"]["WFInput"]["Value"]["VariableName"]


def test_foreach_inside_polling_loop_uses_apple_loop_depth():
    item = reference("Repeat Item")
    next_item = reference("Repeat Item")
    index = reference("Repeat Index")
    actions = [loop("count", 0), index, loop("each", 0), item,
               loop("each", 2), loop("each", 0), next_item,
               loop("each", 2), loop("count", 2)]
    module.fix_loop_variables({"WFWorkflowActions": actions})
    assert name(item) == name(next_item) == "Repeat Item 2"
    assert name(index) == "Repeat Index"


def test_nested_foreach_and_count_preserve_outer_variable_references():
    outer = reference("Repeat Item")
    inner = reference("Repeat Item 2")
    index = reference("Repeat Index")
    actions = [loop("each", 0), loop("count", 0), loop("each", 0),
               outer, inner, index, loop("each", 2), loop("count", 2), loop("each", 2)]
    module.fix_loop_variables({"WFWorkflowActions": actions})
    assert name(outer) == "Repeat Item"
    assert name(inner) == "Repeat Item 3"
    assert name(index) == "Repeat Index 2"
