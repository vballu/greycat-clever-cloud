"""The distribution of the tools tests between pytest-xdist processes (--dist loadscope, scripts/verify.sh).

loadscope runs the functions of a module together, and each class apart: its scope is the test id cut at its last
`::`. The cases of the longest tools test are dealt into classes. Each case must sit in exactly one class: a case dealt
twice would run twice, a case left out would never run, and the counts of verify.sh would not see either (they compare
the tests collected with the tests that ran). And no parameter id may hold `::`: the test would leave its module.
Each test function of test_integration_storage_footprint.py sits in a class of its own, its body inside the method:
a test left in the module itself would run apart from the classes. The module is checked twice. As written (`ast`,
the whole tree): a class copied under the same name would hide the first one from the imported module, a subclass
would run the tests of its base a second time, and no import or assignment may bind a test name. As imported (the
objects that pytest collects): a class brought in by an import, defined under `if` or `try`, or a method bound twice
in a class body (`test_b = test_a`) shows there.
loadscope hands out the units with the most tests first: these classes, of one test function each (two parametrised
cases for one of them), are the smallest units and run last, at the end of the step. Each must therefore stay within
half its timeout (120 s, `TEST_TIMEOUT_SECONDS`): the longest, TestAnUploadRefusedForLackOfCache, takes about 30 s
in a tools step on GreyCat 8.4.666 and a 16-core Linux x86_64 runner.
"""
import ast
import subprocess
import sys
from pathlib import Path

import test_integration_index_reload as index_reload
import test_integration_storage_footprint as storage_footprint

HERE = Path(__file__).resolve().parent


def cases_of(cls):
    method = cls.test_a_load_cut_in_any_pass_then_resumed_from_another_set_is_right_or_refused
    (mark,) = [mark for mark in method.pytestmark if mark.name == "parametrize"]
    return list(mark.args[1])


def test_each_cut_case_sits_in_exactly_one_class():
    classes = [getattr(index_reload, f"TestALoadCutPart{k}") for k in range(1, index_reload.CUT_PARTS + 1)]
    dealt = [case for cls in classes for case in cases_of(cls)]
    assert len(set(index_reload.CUT_CASES)) == len(index_reload.CUT_CASES)
    assert sorted(dealt) == sorted(index_reload.CUT_CASES)
    assert not hasattr(index_reload, f"TestALoadCutPart{index_reload.CUT_PARTS + 1}")


def is_test_name(name):
    return name.startswith(("test", "Test"))


def test_each_storage_footprint_test_sits_in_a_class_of_its_own():
    # as written, the whole tree
    module = ast.parse(Path(storage_footprint.__file__).read_text(), filename=storage_footprint.__file__)
    classes = [node for node in module.body if isinstance(node, ast.ClassDef) and is_test_name(node.name)]
    names = [node.name for node in classes]
    assert len(names) == 8 and len(set(names)) == 8, names
    everywhere = [node for node in ast.walk(module) if isinstance(node, ast.ClassDef) and is_test_name(node.name)]
    assert everywhere == classes, [node.name for node in everywhere]
    methods = []
    for node in classes:
        assert node.bases == [] and node.keywords == [], node.name
        tests = [item for item in node.body
                 if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and is_test_name(item.name)]
        assert len(tests) == 1, (node.name, [item.name for item in tests])
        methods += tests
    functions = [node for node in ast.walk(module)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and is_test_name(node.name)]
    assert [node.name for node in functions if not any(node is method for method in methods)] == []
    # no import or assignment binds a test name, anywhere (an alias, a copy, a test brought from another module)
    bound = [node.id for node in ast.walk(module) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)]
    bound += [alias.asname or alias.name.split(".")[0] for node in ast.walk(module)
              if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names]
    assert [name for name in bound if is_test_name(name) or name == "*"] == []
    # as imported: the objects that pytest collects
    objects = vars(storage_footprint)
    assert [name for name, value in objects.items() if name.startswith("test") and callable(value)] == []
    collected = {name: value for name, value in objects.items() if name.startswith("Test") and isinstance(value, type)}
    assert sorted(collected) == sorted(names)
    for name, cls in collected.items():
        assert len([method for method in dir(cls) if method.startswith("test")]) == 1, name


def test_no_test_id_holds_a_double_colon_in_its_parameters():
    """Every tools test, collected as the step collects them: the part between brackets never holds `::`."""
    done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
                          cwd=HERE, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    ids = [line for line in done.stdout.splitlines() if "::" in line]
    assert len(ids) > 900, done.stdout[-2000:]
    assert [test for test in ids if "[" in test and "::" in test.split("[", 1)[1]] == []
