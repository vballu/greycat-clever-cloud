import json

import generate


def test_same_seed_same_series_and_made_up_labels(tmp_path):
    out = tmp_path / "s.ndjson"
    generate.main(["--apps", "4", "--orgs", "2", "--points", "5", "--out", str(out)])
    lines = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(lines) == 4 * len(generate.CLASSES)
    assert lines == list(generate.series(4, 2, 5, 1))
    assert {line["l"]["app_id"] for line in lines} == {"app_1", "app_2", "app_3", "app_4"}
    assert {line["l"]["owner_id"] for line in lines} == {"orga_1", "orga_2"}
    times = [t for t, _ in lines[0]["v"]]
    assert times == sorted(times) and len(set(times)) == 5


def test_another_seed_other_values():
    assert list(generate.series(1, 1, 3, 1)) != list(generate.series(1, 1, 3, 2))
