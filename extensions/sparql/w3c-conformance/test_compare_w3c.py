from compare_w3c import BNODE, classify, norm


def rep(errors=0, triples=1):
    return {"errors": errors, "triples": triples, "lines": 1}


def test_norm_bnode():
    assert norm("_:abc") == BNODE
    assert norm("<http://a>") == "<http://a>"


def test_negative_rejected_by_error():
    assert classify("negative", rep(errors=1), set(), None) == "invalid and rejected"


def test_negative_rejected_when_nothing_stored():
    assert classify("negative", rep(triples=0), set(), None) == "invalid and rejected"


def test_negative_silently_accepted():
    assert classify("negative", rep(), {("a", "b", "c")}, None) == "invalid and accepted"


def test_positive_identical():
    t = {("<s>", "<p>", '"o"')}
    assert classify("positive", rep(), t, t) == "valid and identical"


def test_positive_distorted():
    assert classify("positive", rep(), {("<s>", "<p>", "o")}, {("<s>", "<p>", '"o"')}) == "valid and distorted"


def test_positive_loss():
    assert classify("positive", rep(errors=1), set(), {("<s>", "<p>", '"o"')}) == "valid with loss"


def test_reference_accepts_minimal_whitespace(tmp_path):
    from compare_w3c import reference_triples
    f = tmp_path / "t.nt"
    f.write_text('<http://example/s><http://example/p>"x"@en.\n_:a <http://example/p> <http://example/o> .\n')
    assert reference_triples(f) == {
        ("<http://example/s>", "<http://example/p>", '"x"@en'),
        (BNODE, "<http://example/p>", "<http://example/o>"),
    }
