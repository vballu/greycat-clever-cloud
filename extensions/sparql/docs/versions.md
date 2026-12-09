# Versions

This page is for contributors who release the repository: it gives the versioning rules and the change log.

## Rules

| Rule | Detail |
|---|---|
| Tag | `v<major>.<minor>.<patch>`, an annotated tag signed with an SSH key. A published tag never moves. |
| Major, minor, patch | Major: a new capability or a breaking change. Minor: an addition that breaks nothing. Patch: fixes only. |
| Scope | One version covers the whole repository. Deploy GreyCat's program, the bridge and the tools of the SPARQL extension from one commit, never while a sorted load runs. |
| When | After a green full run of `scripts/verify.sh`, with everything committed and merged into `main`. |
| Change log | Each batch of work adds a line under "Next version"; the section takes its title when the tag is created. |

A version title is `Version <major>`, then the release date for later releases of the same major, then "second release" and so on when the dated title is taken. The full number is on the first line of the section, as the tag.

## Change log

Newest first.

## Next version

- Added: in `examples/sparql`, `bridge_settings` gives the bridge further settings, beside `BRIDGE_UNION_DEFAULT_GRAPH=1` that the example keeps.
- Changed: on `/greycat/sparql`, a group of the query (in braces, a UNION branch, the group of an OPTIONAL or of a GRAPH) that holds only joins may hold a `BIND` reading what the parts before it always bind, and filters on what it always binds; it is then asked with the values already found, instead of being read whole first, when a single row is found so far or one subject or object of the first part it reads is bound in every row. The filters of the group of an OPTIONAL still read the rows found so far, and a group with a word search keeps the rule of version 1.1.0. The label lookups of Sparklis and the element and image queries of Graph Explorer and Reactodia read only the resources asked for. Rows may come in another order when the query has no `ORDER BY`.
- Changed: on `/greycat/sparql`, a `VALUES` of 1,000 rows at most with a column without `UNDEF` that is a subject or an object of the first part read after it is joined first, wherever it is written in its group, and before the pattern of a query that is not grouped when it follows the query; not when one of these triple patterns has a constant subject or object or runs a word search whose words come from a variable, nor when another `VALUES` stands before that part: one `VALUES` at most goes first, and a group whose order of evaluation starts with a `VALUES`, written or moved first, is asked with the values already found only for a single row. The links queries of Graph Explorer and Reactodia, which write their `VALUES` after the pattern, read only the resources asked for.
- Changed: on `/greycat/sparql`, a query under a `LIMIT` reads only as far as the rows it returns need, also with `DISTINCT`, `OFFSET`, a `FILTER`, a `BIND`, a `UNION`, or a path before its first pattern: it reads in rounds, twice as far each time, and counts its rows after `DISTINCT` and `OFFSET`. A query whose first reading is a word search is read whole, once, as before. The neighbours and class instances queries of Graph Explorer and Reactodia read the links of a resource, or the instances of a class, only as far as their `LIMIT`. A query that has fewer rows than its `LIMIT` does two to three times the work of one reading, with the same memory at its highest: the risk is the time limit ([sparql-guide.md](sparql-guide.md#limit-on-the-native-engine)).

## Version 1, 8 December 2026, second release

Tag `v1.1.0`.

- Added: in `examples/sparql`, `writer_username` opens SPARQL updates through the bridge, with the password in the `writer_password` output.
- Added: an Explorer account `editor` of role `full_admin` (every permission of the triple store and GreyCat's account administration), set up by `editor = true` in `examples/sparql` and `extensions/sparql/deploy`, its password then in the `account_passwords` output, or by the setting `GC_EDITOR_PASSWORD` for a run with `hooks/project.sh`; `admin` keeps its read-only role.

## Version 1, 8 December 2026

Tag `v1.0.1`.

- Fixed: on a busy Linux machine, the launcher's check that GreyCat holds its port no longer slows its start.
- Fixed: the Explorer section of [greycat.md](../../../docs/greycat.md) shows screenshots from a deployment, and says what the Performance page needs to show figures.

## Version 1

Tag `v1.0.0`.

- Added: the first version. GreyCat on Clever Cloud in one repository: a Linux runtime with an FS Bucket, or a CKE cluster with a Ceph volume, each deployable alone in one command; the hello, metrics and sparql examples; and the SPARQL extension, a SPARQL 1.1 triple store on GreyCat with two engines (Oxigraph inside the bridge, and a native GCL engine), password accounts and Biscuit tokens, federated queries, bulk loading with verification, word search, a write quota per client, backup and restore, and monitoring endpoints. What the triple store does is described in [overview.md](overview.md).

Tested with GreyCat 8.4.666, Explorer 8.4.133, `pyoxigraph` 0.5.13, Rust 1.95 or later and Python 3.15.
