#!/usr/bin/env bash
# shellcheck disable=SC2034  # a declaration file: every variable here is read by the launcher scripts that source it
# The declaration of the triple store to the launcher (deploy/launcher), for a local run: scripts/link_launcher.sh puts
# it at scripts/project.sh of the server folder, where build.sh, install_greycat.sh, run.sh and warmup.sh, which know
# nothing about the project, read it with `source`. A deployment passes the same values through deploy/linux (the
# `program` output of extensions/sparql/deploy, held equal to this file by its tests). The launcher contract, every
# declaration and its value when the project does not set it: deploy/launcher/README.md.
#
# PROJECT_PREFIXES: the setting prefixes the launcher controls in addition to GC_. A setting with one of these prefixes
#   that the project does not declare stops the start.
PROJECT_PREFIXES="TRIPLESTORE_"
# PROJECT_SETTINGS: the GC_ and TRIPLESTORE_ settings specific to the project, in addition to those of any project.
PROJECT_SETTINGS="GC_BACKUPS_MAX"
# PROJECT_CEILINGS: the engine's ceilings, read by GreyCat on every query. Decimal integers, 0 included
#   ("no ceiling"); they are accepted without being named in PROJECT_SETTINGS.
PROJECT_CEILINGS="TRIPLESTORE_QUERY_TIMEOUT_SECONDS TRIPLESTORE_SOLUTIONS_MAX TRIPLESTORE_VALUE_MAX_KIB TRIPLESTORE_QUERY_MEMORY_MAX_MIB TRIPLESTORE_READ_WEIGHT_PERCENT
  TRIPLESTORE_QUERY_TEXT_MAX_KIB TRIPLESTORE_RESPONSE_MAX_MIB TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX TRIPLESTORE_WORDS_PER_LITERAL_MAX TRIPLESTORE_WORD_INDEX_TURN_MILLISECONDS
  TRIPLESTORE_PAGE_MAX TRIPLESTORE_IRI_MAX_BYTES TRIPLESTORE_GRAPHS_MAX TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE"
# PROJECT_RANGES: the project settings with a range of their own, "name:smallest:largest". Outside the range, 0
#   included, the start stops. A name declared here is an accepted setting, even if named nowhere else.
#   TRIPLESTORE_IRI_MAX_BYTES: the length bound for IRIs and blank node labels; at 16,384, 128 graph names stored in
#   one GreyCat block take 2 MiB, half the block leak threshold. TRIPLESTORE_GRAPHS_MAX: the bound on the number of
#   graphs (100,000 by default); whatever reads every graph reads one node per graph, and beyond a million a list of
#   the graphs no longer fits within a query's timeout.
#   TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE: the graph creation rate for accounts without `load` (5,000 by default), so
#   that a bridge account cannot reach the bound on the number of graphs in a few seconds.
#   The engine's constants are the reference for these three ranges (NTriples::IRI_MAX_LEAST and IRI_MAX_MOST,
#   Graph::GRAPHS_MAX_LEAST and GRAPHS_MAX_MOST, Graph::CREATIONS_PER_MINUTE_LEAST and CREATIONS_PER_MINUTE_MOST):
#   the launcher cannot read GCL, so this copy is held equal to them by tests/test_declared_once.py.
PROJECT_RANGES="TRIPLESTORE_IRI_MAX_BYTES:256:16384 TRIPLESTORE_GRAPHS_MAX:1:1000000 TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE:1:1000000"
# PROJECT_START_CHECK: the GreyCat function that reports which registrations made by `main` are missing, and returns
#   "registrations: complete" if none is.
#   run.sh calls it with the root token after the first answer, and stops the start if a registration is missing:
#   GreyCat 8.4.666 does not stop on an error raised in `main`, and serves without the registrations that follow it.
PROJECT_START_CHECK="load_api::missing_registrations"
# PROJECT_SECRETS: the project's secrets that are not account passwords, taken out of the environment like them. The
#   triple store has none beyond those of the accounts and the warm-up.
PROJECT_SECRETS=""
# PROJECT_ACCOUNTS: the accounts set up at every start, in addition to the admin account, "account:password setting"
#   (the role is the account name) or "account:role:password setting". An account whose password setting is not set
#   is not set up. writer: the bridge's write account (GREYCAT_WRITE_USER), with no power over revoked tokens; reader:
#   the bridge's account, read-only; editor: an Explorer account of role full_admin, every permission of the triple
#   store and GreyCat's account administration, for an installation that wants one beside the read-only admin. An
#   account set up once stays in the storage when its password setting goes: runtime::Identity::remove removes it.
PROJECT_ACCOUNTS="automate:GC_AUTOMATE_PASSWORD editor:full_admin:GC_EDITOR_PASSWORD reader:GC_READER_PASSWORD writer:GC_WRITER_PASSWORD"
# PROJECT_ADMIN_ROLE: the role of the operator's admin account when GC_ADMIN_ROLE is not set. viewer: read and
#   open the Explorer, with no power over accounts or revoked tokens.
PROJECT_ADMIN_ROLE="viewer"
# PROJECT_WARM_UP_*: the warm-up (GC_WARM_UP=1). Each line of the list is the first argument of
#   PROJECT_WARM_UP_FUNCTION, followed by PROJECT_WARM_UP_ARGUMENTS: here, a SPARQL query over the union of the graphs.
#   The account is PROJECT_WARM_UP_ACCOUNT, its password GC_WARM_UP_PASSWORD, otherwise
#   PROJECT_WARM_UP_PASSWORD.
PROJECT_WARM_UP_FUNCTION="sparql_api::query"
PROJECT_WARM_UP_ARGUMENTS="true,null,null"
PROJECT_WARM_UP_ACCOUNT="reader"
PROJECT_WARM_UP_PASSWORD="GC_READER_PASSWORD"
PROJECT_WARM_UP_FILE="hooks/warmup.txt"
# PROJECT_BUILD_HOOK: run by scripts/build.sh before the GCL tests. Here, it writes the arithmetic table, which git does
#   not track.
PROJECT_BUILD_HOOK="hooks/generate_tests.sh"
# PROJECT_BACKUPS: 1, GreyCat's backups go in the storage folder, beside the database (backups/, GC_BACKUPS_MAX)
PROJECT_BACKUPS=1
# PROJECT_FILES_ON_STORE: 0, GreyCat's files/ folder stays in the code folder, outside the storage. It only holds transient
#   uploads: the documents the automate account uploads under files/automate/ before importing them, background task
#   results and GreyCat's log (files/root/). The scan run by `main` deletes everything outside files/automate/ and
#   files/root/ every 10 s. On the storage, every upload and this scan would go through the persistent disk, for files
#   that a redeployment has no need to keep.
PROJECT_FILES_ON_STORE=0
