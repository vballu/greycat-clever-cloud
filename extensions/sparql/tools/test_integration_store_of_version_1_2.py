"""A storage written by version 1.2.0 opens under this version as it is, and answers the same.

Version 1.2.0 stores no object sets (`Graph.objects`, the distinct resource objects of each predicate), nor did 1.1.0,
whose store is the same: its graphs keep none after the upgrade, nothing is run to open them, a query of the distinct
objects of a predicate reads their triples, and their writes add no set. A graph created since keeps its sets, and
keeps them across a restart; a graph loaded in bulk gets them by the pass of the loader.
The way back: version 1.2.0 opens a store that holds sets, reads it and writes to it, and drops the sets of every graph,
those it does not write to included. Opened again by this version, each graph keeps none and answers from its triples,
the triples 1.2.0 wrote included; a graph loaded in bulk takes the pass of its sets again (LOAD_OBJECTS), the count of
its former pass, which 1.2.0 keeps, being void without the sets.

The program of version 1.2.0 is taken from the tag `v1.2.0` of this repository (`git archive`): its sources and its
project, with the GreyCat program and libraries of this checkout, the same GreyCat version (8.4.666 in both
project.gcl). A repository without the tag fails the test: a test that cannot run is a failure, not a skip.
Requirements: GreyCat in ../server/bin, git, and the tags of the repository.
"""
import io
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

import bulk_sort
import test_integration_loading as loading
import verify

REPOSITORY = Path(__file__).resolve().parents[3]
TAG = "v1.2.0"
TYPE = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"


def program_of(tag, folder):
    """The server folder of the program of the triple store at `tag`, in `folder/server`, as `own_home` makes one for
    the current program: the sources and the project of the tag, the GreyCat program, libraries and launcher scripts
    of this checkout."""
    found = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}"],
                           capture_output=True, text=True)
    if found.returncode != 0:
        pytest.fail(f"tag {tag} is missing from the repository: fetch the tags (git fetch --tags), then run the test again")
    archive = subprocess.run(["git", "-C", str(REPOSITORY), "archive", tag, "extensions/sparql/server/src",
                              "extensions/sparql/server/project.gcl"], capture_output=True, check=True).stdout
    old = folder / "old"
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(old, filter="data")
    home = folder / "server"
    home.mkdir()
    for name in ("bin", "lib"):
        (home / name).symlink_to(loading.SERVER / name)
    for name in ("src", "project.gcl"):
        (home / name).symlink_to(old / "extensions" / "sparql" / "server" / name)
    shutil.copytree(loading.SERVER / "scripts", home / "scripts", ignore=shutil.ignore_patterns("test_*", "__pycache__"))
    return home


def started(tmp_path_factory, folder):
    """A GreyCat on the storage of `folder`, with the program of `folder/server`, or the current one when there is
    none. Returns (the running fixture, to close to stop it; the client)."""
    running = loading.running_greycat(tmp_path_factory, store=folder)
    return running, next(running)


def answered(gc, query):
    """The values of `?t` that the native engine answers, sorted."""
    answer = gc.call("sparql_api::query", [query, True, None, None], 600)
    answer = json.loads(answer) if isinstance(answer, str) else answer
    return sorted(binding["t"]["value"] for binding in answer["results"]["bindings"])


def types_of(gc, graph):
    return answered(gc, f"SELECT DISTINCT ?t WHERE {{ GRAPH {graph} {{ ?s a ?t }} }}")


def lines(prefix, count, types):
    return [f"<urn:e:{prefix}{i}> {TYPE} <urn:e:T{i % types}> ." for i in range(count)] + \
        [f'<urn:e:{prefix}{i}> <urn:e:label> "{prefix} {i}" .' for i in range(count)]


def sorted_set(folder):
    """The sorted set of the Nantes example, with its object sets: (its folder, its manifest)."""
    out, work = folder / "sorted", folder / "work"
    out.mkdir()
    work.mkdir()
    return out, bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(loading.NT)), out, work, log=lambda _: None)


class TestAStoreOfVersion12:
    @pytest.mark.timeout(900)  # five GreyCat starts on one storage, two of them building the program of v1.2.0
    def test_a_store_of_version_1_2_opens_unchanged_and_answers_without_object_sets(self, tmp_path_factory):
        folder = tmp_path_factory.mktemp("store_1_2")
        old, new, still, bulk = "<urn:e:old>", "<urn:e:new>", "<urn:e:still>", "bulk"
        files = sorted_set(tmp_path_factory.mktemp("sorted_1_2"))
        program_of(TAG, folder)
        running, gc = started(tmp_path_factory, folder)
        try:
            gc.call("load_api::ingest", [old, lines("o", 40, 3)])
            stats = gc.call("load_api::stats", [old])
            # the program of 1.2.0 indeed: it knows no object sets
            assert stats["triples"] == 80 and "objects_indexed" not in stats
            before = types_of(gc, old)
        finally:
            running.close()
        assert before == ["urn:e:T0", "urn:e:T1", "urn:e:T2"]
        # the current program on the same storage: nothing to run first
        shutil.rmtree(folder / "server")
        running, gc = started(tmp_path_factory, folder)
        try:
            stats = gc.call("load_api::stats", [old])
            assert stats["triples"] == 80 and stats["objects_indexed"] is False
            assert gc.call("load_api::objects_of", [old, TYPE]) == {"state": "unkept", "members": []}
            assert types_of(gc, old) == before
            # its writes keep no set, and the query reads the triples, the new one included
            gc.call("load_api::ingest", [old, [f"<urn:e:x> {TYPE} <urn:e:T9> ."]])
            gc.call("load_api::remove_triples", [old, [f"<urn:e:o0> {TYPE} <urn:e:T0> ."]])
            assert gc.call("load_api::objects_of", [old, TYPE])["state"] == "unkept"
            assert types_of(gc, old) == [*before, "urn:e:T9"]
            # a graph created now keeps its sets
            for graph in (new, still):
                gc.call("load_api::ingest", [graph, lines("n", 30, 2)])
                assert gc.call("load_api::stats", [graph])["objects_indexed"] is True
                assert gc.call("load_api::objects_of", [graph, TYPE]) == {"state": "exact", "members": ["<urn:e:T0>", "<urn:e:T1>"]}
            # the union of the graphs: some answer from their sets, the other from its triples
            assert answered(gc, "SELECT DISTINCT ?t WHERE { ?s a ?t }") == [*before, "urn:e:T9"]
            # a graph loaded in bulk gets its sets by the pass of the loader
            stats, _ = loading.load(gc, bulk, files, tmp_path_factory.mktemp("load_1_2"), objects=True)
            assert stats["objects_indexed"] is True
            assert gc.call("load_api::objects_of", [bulk, "<e:type>"]) == {"state": "exact", "members": ["<e:City>", "<e:Country>"]}
        finally:
            running.close()
        # restarted, the sets are where they were written
        running, gc = started(tmp_path_factory, folder)
        try:
            assert gc.call("load_api::objects_of", [new, TYPE]) == {"state": "exact", "members": ["<urn:e:T0>", "<urn:e:T1>"]}
            assert types_of(gc, new) == ["urn:e:T0", "urn:e:T1"]
            assert types_of(gc, old) == [*before, "urn:e:T9"]
            # the verification compares the sets with the triples
            sample = [(f"<urn:e:n{i}>", TYPE, f"<urn:e:T{i % 2}>") for i in range(30)]
            # (each type receives 15 links: under a ceiling of 1 link, it is not looked up, and counted)
            for most, unread in ((1000, 0), (1, 2)):
                found = verify.by_objects(sample, new, lambda g, p: gc.call("load_api::objects_of", [g, p], 600),
                                          lambda g, s, p, o: gc.call("sparql_api::match", [g, s, p, o, 0, 1], 600),
                                          lambda g, p, o, most=most: gc.call("load_api::has_incoming", [g, o, p, o, most], 600) is None)
                assert found == (30, [], 0, unread)
        finally:
            running.close()
        # back to 1.2.0 on the same storage: it opens it, reads the graph that held sets, and writes to it; `still` and
        # the graph loaded in bulk are left alone
        shutil.rmtree(folder / "server")
        shutil.rmtree(folder / "old")
        program_of(TAG, folder)
        running, gc = started(tmp_path_factory, folder)
        try:
            assert "objects_indexed" not in gc.call("load_api::stats", [new])
            assert types_of(gc, new) == ["urn:e:T0", "urn:e:T1"]
            gc.call("load_api::ingest", [new, [f"<urn:e:z> {TYPE} <urn:e:T8> ."]])
            assert types_of(gc, new) == ["urn:e:T0", "urn:e:T1", "urn:e:T8"]
        finally:
            running.close()
        # and up again: every graph keeps no set, those 1.2.0 did not write to included, answers from its triples, and
        # its writes keep none
        shutil.rmtree(folder / "server")
        running, gc = started(tmp_path_factory, folder)
        try:
            for graph in (old, new, still, bulk):
                assert gc.call("load_api::stats", [graph])["objects_indexed"] is False, graph
            for graph in (old, new, still):
                assert gc.call("load_api::objects_of", [graph, TYPE])["state"] == "unkept", graph
            assert types_of(gc, new) == ["urn:e:T0", "urn:e:T1", "urn:e:T8"]
            assert types_of(gc, old) == [*before, "urn:e:T9"]
            assert types_of(gc, still) == ["urn:e:T0", "urn:e:T1"]
            # the graph loaded in bulk: the count of its former pass is void, and the pass of the loader gives the sets
            # again from the same sorted set
            assert gc.call("bulk_api::bulk_progress", [bulk])["objects"] == 0
            stats, _ = loading.load(gc, bulk, files, tmp_path_factory.mktemp("reload_1_2"), objects=True)
            assert stats["objects_indexed"] is True
            assert gc.call("load_api::objects_of", [bulk, "<e:type>"]) == {"state": "exact", "members": ["<e:City>", "<e:Country>"]}
        finally:
            running.close()
