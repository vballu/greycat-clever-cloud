from convert_rdfxml import convert

RDF = """<?xml version="1.0" encoding="utf-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:skos="http://www.w3.org/2004/02/skos/core#">
  <skos:Concept rdf:about="http://example.org/concept/08133">
    <skos:prefLabel xml:lang="DE">Güter</skos:prefLabel>
    <skos:altLabel>a "quoted"\tlabel</skos:altLabel>
  </skos:Concept>
</rdf:RDF>
"""


def test_convert_writes_canonical_ntriples(tmp_path):
    src, dest = tmp_path / "in.rdf", tmp_path / "out.nt"
    src.write_text(RDF, encoding="utf-8")
    assert convert(str(src), str(dest)) == 3
    lines = dest.read_text(encoding="utf-8").splitlines()
    assert '<http://example.org/concept/08133> <http://www.w3.org/2004/02/skos/core#prefLabel> "Güter"@de .' in lines
    assert '<http://example.org/concept/08133> <http://www.w3.org/2004/02/skos/core#altLabel> "a \\"quoted\\"\\tlabel" .' in lines
    assert all("\t" not in line for line in lines)


def test_convert_turtle_with_prefixes(tmp_path):
    src, dest = tmp_path / "in.ttl", tmp_path / "out.nt"
    src.write_text('@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n'
                   '<http://example.org/resource/Nantes> rdfs:label "Nantes"@fr .\n', encoding="utf-8")
    assert convert(str(src), str(dest), "turtle") == 1
    assert dest.read_text(encoding="utf-8") == (
        '<http://example.org/resource/Nantes> <http://www.w3.org/2000/01/rdf-schema#label> "Nantes"@fr .\n')


def test_convert_turtle_with_empty_base(tmp_path):
    src, dest = tmp_path / "in.ttl", tmp_path / "out.nt"
    src.write_text('@base <> .\n<http://example.org/resource/Nantes> <http://www.w3.org/2000/01/rdf-schema#label> '
                   '"Nantes"@fr , "Naoned"@br .\n', encoding="utf-8")
    assert convert(str(src), str(dest), "turtle", "http://example.org/") == 2
