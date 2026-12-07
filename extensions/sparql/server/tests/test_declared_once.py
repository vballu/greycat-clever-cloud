"""Each setting is declared once, or its copies are held equal here.

The launcher checks three ranges before GreyCat starts (PROJECT_RANGES, in hooks/project.sh), and the engine checks
the same ranges on every read of the setting (its constants, in src/model). The engine's constants are the reference:
the launcher cannot read GCL, so its copy is held equal to them here. The same holds for the three ceilings that the
bridge and GreyCat each read under a name of their own.
"""
import re
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent
MODEL = SERVER / "src" / "model"

# each range of PROJECT_RANGES, and the GCL file and constants that hold it in the engine
ENGINE = {
    "TRIPLESTORE_IRI_MAX_BYTES": ("ntriples.gcl", "IRI_MAX_LEAST", "IRI_MAX_MOST"),
    "TRIPLESTORE_GRAPHS_MAX": ("graph.gcl", "GRAPHS_MAX_LEAST", "GRAPHS_MAX_MOST"),
    "TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE": ("graph.gcl", "CREATIONS_PER_MINUTE_LEAST", "CREATIONS_PER_MINUTE_MOST"),
}


def constant(text, name):
    found = re.findall(rf"^\s*static {name}: int = (\d+);$", text, re.MULTILINE)
    assert len(found) == 1, (name, found)
    return int(found[0])


def project_ranges():
    found = re.findall(r'^PROJECT_RANGES="([^"]*)"$', (SERVER / "hooks" / "project.sh").read_text(), re.MULTILINE)
    assert len(found) == 1, found
    ranges = {}
    for item in found[0].split():
        name, least, most = item.split(":")
        ranges[name] = (int(least), int(most))
    return ranges


def test_the_ranges_of_the_launcher_are_those_of_the_engine():
    ranges = project_ranges()
    assert set(ranges) == set(ENGINE)
    for name, (file, least, most) in ENGINE.items():
        text = (MODEL / file).read_text()
        assert ranges[name] == (constant(text, least), constant(text, most)), name


BRIDGE = SERVER.parent / "bridge" / "src"


def found_once(pattern, text, what):
    found = re.findall(pattern, text)
    assert len(found) == 1, (what, found)
    return int(found[0].replace("_", ""))


def test_the_twin_ceilings_of_the_bridge_and_of_greycat_have_the_same_defaults():
    """Three ceilings exist twice, once in the bridge and once in GreyCat, since two processes read them: the length
    of an IRI, the size of a response, the size of a query text (the bridge's federated text, GreyCat's text). An
    installation sets both names from one value; their defaults, and the bounds of the IRI ceiling, are held equal
    here."""
    config = (BRIDGE / "config.rs").read_text()
    source = (BRIDGE / "source.rs").read_text()
    engine = (SERVER / "src" / "sparql" / "engine.gcl").read_text()
    ntriples = (MODEL / "ntriples.gcl").read_text()
    for bridge, greycat in (("BRIDGE_RESPONSE_MAX_MIB", "TRIPLESTORE_RESPONSE_MAX_MIB"),
                            ("BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB", "TRIPLESTORE_QUERY_TEXT_MAX_KIB")):
        ours = found_once(rf'number\(\s*"{bridge}",\s*([0-9_]+),', config, bridge)
        theirs = found_once(rf'SpLimits::setting\("{greycat}", ([0-9]+)\)', engine, greycat)
        assert ours == theirs, (bridge, ours, greycat, theirs)
    for name in ("IRI_MAX_DEFAULT", "IRI_MAX_LEAST", "IRI_MAX_MOST"):
        ours = found_once(rf"pub const {name}: usize = ([0-9_]+);", source, name)
        assert ours == constant(ntriples, name), name
