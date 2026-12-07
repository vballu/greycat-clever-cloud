"""Converts an RDF file (RDF/XML, Turtle, N-Triples) into canonical N-Triples, as Oxigraph writes them.

Usage: convert_rdfxml.py SOURCE DEST [rdfxml|turtle|ntriples] [BASE_IRI]  (SOURCE "-" reads standard input)
"""
import sys

import pyoxigraph as ox

FORMATS = {"rdfxml": ox.RdfFormat.RDF_XML, "turtle": ox.RdfFormat.TURTLE, "ntriples": ox.RdfFormat.N_TRIPLES}


def convert(src, dest, fmt="rdfxml", base_iri=None):
    source = {"input": sys.stdin.buffer} if src == "-" else {"path": src}
    if base_iri:  # required when the file declares an empty base ("@base <>")
        source["base_iri"] = base_iri
    seen = 0
    with open(dest, "w", encoding="utf-8") as out:
        for t in ox.parse(format=FORMATS[fmt], **source):
            out.write(f"{t.subject} {t.predicate} {t.object} .\n")
            seen += 1
    return seen


if __name__ == "__main__":
    print(convert(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "rdfxml",
                  sys.argv[4] if len(sys.argv) > 4 else None))
