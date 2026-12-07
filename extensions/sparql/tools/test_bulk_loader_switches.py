"""Bulk loader, without GreyCat: a switch (RELOAD_WORDS, RELOAD_VALUE_KEYS, LOAD_WORDS) written any other way than "1" is
refused, and "1" is read."""
import pytest

import bulk_load
from test_bulk_load import FINISHED, MANIFEST, Target, run_main


# --- a switch written any other way than "1" is refused, not ignored --------------------------------------------

@pytest.mark.parametrize("name", ["RELOAD_WORDS", "RELOAD_VALUE_KEYS", "LOAD_WORDS"])
@pytest.mark.parametrize("value", ["yes", "true", "01", " 1"])
def test_a_switch_written_another_way_is_refused_not_ignored(monkeypatch, tmp_path, capsys, name, value):
    """The bulk sort refuses `SORT_WORDS_ONLY=yes` as an unknown value, and so does the loader for RELOAD_WORDS,
    RELOAD_VALUE_KEYS and LOAD_WORDS. Read with `== "1"`, any other spelling would mean "not asked": step 4 run with
    RELOAD_WORDS=yes would empty nothing, reload nothing, and end with "bulk load finished and matching the manifest",
    exit code 0. A setting the tool cannot read must stop it, naming the setting."""
    gc = Target(FINISHED)
    refused = None
    try:
        run_main(monkeypatch, tmp_path, gc, **{name: value})
    except (SystemExit, bulk_load.Stop) as e:
        refused = e
    said = capsys.readouterr().out
    print("refusal:", refused, "; calls:", [fn for fn in gc.calls if "reset" in fn or "words" in fn], "; last line:",
          said.strip().splitlines()[-1][:160])
    assert refused is not None and name in str(refused), f"{name}={value!r} ignored, and the loader says it has finished"


def test_the_switch_written_1_is_read(monkeypatch, tmp_path):
    """Written "1", the switch is read."""
    gc = Target({**FINISHED, "words_made": 7})
    run_main(monkeypatch, tmp_path, gc, manifest={**MANIFEST, "word_split": 8}, RELOAD_WORDS="1")
    assert "bulk_api::bulk_reset_words" in gc.calls
