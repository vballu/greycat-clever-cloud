"""The engine loop check: no loop without a count or a reason, and the check does catch a fault."""
import engine_loops


def kinds(source, tmp_path):
    path = tmp_path / "sample.gcl"
    path.write_text(source)
    return [engine_loops.classify(body, mark) for _, _, _, body, mark in engine_loops.loops(path)]


def test_no_engine_loop_runs_uncounted():
    rows = engine_loops.inventory()
    faults = [f"{name}:{number} in {function}" for name, number, function, _, kind, _ in rows if kind == "fault"]
    assert faults == []
    # the check really reads the sources: the engine has more than three hundred loops
    assert len(rows) > 300
    # every loop that does not count says why
    assert all(reason for _, _, _, _, kind, reason in rows if kind != "counted")


def test_a_loop_that_counts_on_every_turn_is_counted(tmp_path):
    source = """
    static fn f(rows: Array<int>, limits: SpLimits) {
        for (var i = 0; i < rows.size(); i++) {
            limits.work(1);
            rows.set(i, 0);
        }
    }
    """
    assert kinds(source, tmp_path) == ["counted"]


def test_a_count_under_a_condition_is_a_fault(tmp_path):
    # a count made only under a condition: the turns that do not meet it pass without a step
    source = """
    static fn f(rows: Array<int>, limits: SpLimits) {
        for (var i = 0; i < rows.size(); i++) {
            if (rows[i] > 0) {
                limits.work(1);
            }
        }
    }
    """
    assert kinds(source, tmp_path) == ["fault"]


def test_a_count_in_an_inner_loop_does_not_count_the_outer_one(tmp_path):
    # a count made only in the inner loop: the outer loop turns without counting when the inner one is empty
    source = """
    static fn f(rows: Array<Array<int>>, limits: SpLimits) {
        for (var i = 0; i < rows.size(); i++) {
            for (var j = 0; j < rows[i].size(); j++) {
                limits.work(1);
            }
        }
    }
    """
    assert kinds(source, tmp_path) == ["fault", "counted"]


def test_a_memory_counter_alone_does_not_read_the_clock(tmp_path):
    source = """
    static fn f(rows: Array<int>, limits: SpLimits) {
        while (rows.size() > 0) {
            limits.hold(16);
        }
    }
    """
    assert kinds(source, tmp_path) == ["fault"]


def test_a_reason_makes_a_loop_bounded_or_counted_elsewhere(tmp_path):
    source = """
    static fn f(text: String) {
        // bounded: two turns (`SpNum::FRACTION`)
        for (var i = 0; i < 2; i++) {
        }
        // counted: the caller counts the size of the text
        for (var i = 0; i < text.size(); i++) {
        }
        for (var i = 0; i < text.size(); i++) {
        }
    }
    """
    assert kinds(source, tmp_path) == ["bounded", "counted elsewhere", "fault"]


def test_braces_in_strings_do_not_hide_a_loop(tmp_path):
    source = """
    static fn f(rows: Array<String>, limits: SpLimits) {
        for (var i = 0; i < rows.size(); i++) {
            if (rows[i] == "}" || rows[i].get(0) == '{') {
                limits.work(1);
            }
        }
    }
    """
    assert kinds(source, tmp_path) == ["fault"]


def test_a_count_behind_a_short_circuit_is_a_fault(tmp_path):
    # a count behind a short circuit: after a false condition, the next ones are neither computed nor counted
    source = """
    static fn f(having: Array<SpExpr>, ctx: SpContext) {
        var passes = true;
        for (var i = 0; i < having.size(); i++) {
            if (passes && SpEngine::grouped(having[i], row, null, ctx) != null) {
                passes = false;
            }
        }
        for (var i = 0; i < having.size(); i++) {
            if (SpEngine::grouped(having[i], row, null, ctx) != null && passes) {
                passes = false;
            }
        }
    }
    """
    assert kinds(source, tmp_path) == ["fault", "counted"]


def test_a_bound_names_a_constant_that_exists(tmp_path):
    # A bound written as a number ("18 at most") can be wrong with nothing to hold it. A bound cites its constant.
    source = """
    static fn f(text: String) {
        // bounded: two turns
        for (var i = 0; i < 2; i++) {
        }
        // bounded: `CONSTANT_THAT_DOES_NOT_EXIST` turns at most
        for (var i = 0; i < 2; i++) {
        }
        // bounded: `SpNum::DIGITS_MAX` characters at most
        for (var i = 0; i < text.size(); i++) {
        }
    }
    """
    assert kinds(source, tmp_path) == ["fault", "fault", "bounded"]


def test_a_count_after_a_continue_is_a_fault(tmp_path):
    source = """
    static fn f(rows: Array<int>, limits: SpLimits) {
        for (var i = 0; i < rows.size(); i++) {
            if (rows[i] == 0) {
                continue;
            }
            limits.work(1);
        }
        for (var i = 0; i < rows.size(); i++) {
            limits.work(1);
            if (rows[i] == 0) {
                continue;
            }
        }
    }
    """
    assert kinds(source, tmp_path) == ["fault", "counted"]


def test_the_model_read_functions_are_checked():
    rows = engine_loops.inventory()
    files = {name for name, *_ in rows}
    assert "model/graph.gcl" in files and "model/ntriples.gcl" in files and "sparql/number.gcl" in files
    functions = {function for name, _, function, *_ in rows if name == "model/graph.gcl"}
    assert {"walk", "emit_values", "emit_out", "search_until", "candidates"} <= functions
    # the walks of the word search, through the index and through the values of a known subject
    assert {"rarest", "narrows", "lists_read", "listed", "subject_holds"} <= functions
