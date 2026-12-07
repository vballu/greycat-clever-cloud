//! An update's changes, held in memory on top of the source until they are sent.
//!
//! An update request can chain several operations, each of which must see the effect of the previous ones, and the
//! whole must apply entirely or not at all. The source is therefore written only once, at the end. Meanwhile,
//! `Overlay` shows the engine the source as it would be after the changes computed so far: what is removed is
//! hidden, what is added is shown.

use crate::source::{Change, GraphFilter, Page, Pattern, Row, Source, SourceError};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::sync::Mutex;

/// The cursor of a lookup's last page: the added triples. The source never returns such a cursor.
const ADDED: &str = "\u{1}added";

/// The most triples whose existence one call asks the source about: what GreyCat accepts in one call
/// (`Pattern::HELD_MAX`, `sparql_api.gcl`).
pub const HELD_ROWS: usize = 10_000;
/// The most bytes of terms in a batch (a larger triple goes alone): a batch of long literals does not make a
/// multi-gigabyte call.
pub const HELD_BYTES: usize = 8 << 20;

/// What adding triples one by one does (`Overlay::plan`): triple numbers, in order.
#[derive(Default)]
struct Plan {
    returned: Vec<usize>,
    pushed: Vec<usize>,
    asked: Vec<usize>,
}

#[derive(Default)]
struct State {
    added: Vec<Row>,
    removed: HashSet<Row>,
    /// cleared graphs: nothing the source holds in them is shown
    cleared: HashSet<Option<String>>,
    created: BTreeSet<String>,
    dropped: HashSet<String>,
}

pub struct Overlay<'a> {
    inner: &'a dyn Source,
    state: Mutex<State>,
}

fn matches(pattern: &Pattern, row: &Row) -> bool {
    let graph = match &pattern.graph {
        GraphFilter::Default => row.graph.is_none(),
        GraphFilter::Named(g) => row.graph.as_deref() == Some(g),
        GraphFilter::Any => true,
    };
    let term = |wanted: &Option<String>, value: &str| wanted.as_deref().is_none_or(|w| w == value);
    graph
        && term(&pattern.subject, &row.subject)
        && term(&pattern.predicate, &row.predicate)
        && term(&pattern.object, &row.object)
}

impl<'a> Overlay<'a> {
    pub fn new(inner: &'a dyn Source) -> Self {
        Self {
            inner,
            state: Mutex::new(State::default()),
        }
    }

    fn state(&self) -> Result<std::sync::MutexGuard<'_, State>, SourceError> {
        self.state
            .lock()
            .map_err(|_| SourceError("update unusable".into()))
    }

    #[cfg(test)]
    pub fn add(&self, row: Row) -> Result<(), SourceError> {
        self.add_all(vec![row])
    }

    /// Adds triples, in order. The outcome is that of adding them one by one: a triple removed earlier in the update
    /// comes back without being added; a triple already added, or held by the source, is not added; in a cleared
    /// graph, every triple is added. What the source holds is asked in batches (`Source::held`): one call to GreyCat
    /// for `HELD_ROWS` triples, instead of one per triple: an `INSERT DATA` of 10,000 triples makes one round trip
    /// under the write lock, not 10,000.
    pub fn add_all(&self, rows: Vec<Row>) -> Result<(), SourceError> {
        // the triples whose addition depends on the source, once each
        let asked: Vec<usize> = Self::plan(&*self.state()?, &rows, |_| None).asked;
        let mut stored: HashMap<&Row, bool> = HashMap::with_capacity(asked.len());
        let mut from = 0;
        while from < asked.len() {
            // a batch: at most `HELD_ROWS` triples or `HELD_BYTES` bytes of terms, at least one triple
            let (mut to, mut bytes) = (from, 0usize);
            while to < asked.len()
                && to - from < HELD_ROWS
                && (to == from || bytes + Self::size(&rows[asked[to]]) <= HELD_BYTES)
            {
                bytes += Self::size(&rows[asked[to]]);
                to += 1;
            }
            let batch: Vec<Row> = asked[from..to].iter().map(|at| rows[*at].clone()).collect();
            let answers = self.inner.held(&batch)?;
            if answers.len() != batch.len() {
                return Err(SourceError(format!(
                    "the source answered for {} triples out of {} asked",
                    answers.len(),
                    batch.len()
                )));
            }
            for (at, held) in asked[from..to].iter().zip(answers) {
                stored.insert(&rows[*at], held);
            }
            from = to;
        }
        let mut state = self.state()?;
        let plan = Self::plan(&state, &rows, |row| stored.get(row).copied());
        if !plan.asked.is_empty() {
            return Err(SourceError("internal bridge error: a triple was added without the source saying whether it exists".into()));
        }
        for row in &rows {
            if let Some(g) = &row.graph {
                state.dropped.remove(g);
            }
        }
        for at in &plan.returned {
            state.removed.remove(&rows[*at]);
        }
        let mut pushed = plan.pushed.iter().peekable();
        for (at, row) in rows.into_iter().enumerate() {
            if pushed.next_if(|next| **next == at).is_some() {
                state.added.push(row);
            }
        }
        Ok(())
    }

    /// The bytes of a triple's terms.
    fn size(row: &Row) -> usize {
        row.graph.as_ref().map_or(0, String::len)
            + row.subject.len()
            + row.predicate.len()
            + row.object.len()
    }

    /// What adding triples one by one would do, without changing anything: the numbers of the triples removed
    /// earlier that come back, of those that are added, and of those whose addition depends on the source (the
    /// first occurrence of each triple). `stored` says whether the source holds a triple, or does not know yet.
    /// Once the responses are known, a triple whose addition still depends on the source is an error.
    fn plan(state: &State, rows: &[Row], stored: impl Fn(&Row) -> Option<bool>) -> Plan {
        let before: HashSet<&Row> = state.added.iter().collect();
        let (mut added, mut returned, mut asked) = (HashSet::new(), HashSet::new(), HashSet::new());
        let mut plan = Plan::default();
        for (at, row) in rows.iter().enumerate() {
            if state.removed.contains(row) && returned.insert(row) {
                plan.returned.push(at);
                continue;
            }
            if before.contains(row) || added.contains(row) {
                continue;
            }
            let new = if state.cleared.contains(&row.graph) {
                Some(true)
            } else {
                stored(row).map(|held| !held)
            };
            match new {
                Some(true) => {
                    added.insert(row);
                    plan.pushed.push(at);
                }
                Some(false) => {}
                None if asked.insert(row) => plan.asked.push(at),
                None => {}
            }
        }
        plan
    }

    pub fn remove(&self, row: Row) -> Result<(), SourceError> {
        let mut state = self.state()?;
        if let Some(at) = state.added.iter().position(|r| r == &row) {
            state.added.remove(at);
        } else if !state.cleared.contains(&row.graph) {
            state.removed.insert(row);
        }
        Ok(())
    }

    pub fn clear(&self, graph: Option<String>) -> Result<(), SourceError> {
        let mut state = self.state()?;
        state.added.retain(|r| r.graph != graph);
        state.removed.retain(|r| r.graph != graph);
        state.cleared.insert(graph);
        Ok(())
    }

    /// Drops a named graph.
    pub fn drop_graph(&self, graph: String) -> Result<(), SourceError> {
        self.clear(Some(graph.clone()))?;
        let mut state = self.state()?;
        state.created.remove(&graph);
        state.dropped.insert(graph);
        Ok(())
    }

    pub fn create(&self, graph: String) -> Result<(), SourceError> {
        let mut state = self.state()?;
        state.dropped.remove(&graph);
        state.created.insert(graph);
        Ok(())
    }

    /// The changes to send to the source: drops and clears first, then creations, removals and additions.
    pub fn changes(&self) -> Result<Vec<Change>, SourceError> {
        let state = self.state()?;
        let mut changes = Vec::new();
        let mut dropped: Vec<&String> = state.dropped.iter().collect();
        dropped.sort();
        for g in dropped {
            changes.push(Change::Drop(Some(g.clone())));
        }
        let mut cleared: Vec<&Option<String>> = state.cleared.iter().collect();
        cleared.sort();
        for g in cleared {
            if g.as_ref().is_none_or(|g| !state.dropped.contains(g)) {
                changes.push(Change::Clear(g.clone()));
            }
        }
        for g in &state.created {
            changes.push(Change::Create(g.clone()));
        }
        let by_graph = |rows: Vec<&Row>| {
            let mut graphs: Vec<Option<String>> = rows.iter().map(|r| r.graph.clone()).collect();
            graphs.sort();
            graphs.dedup();
            graphs
                .into_iter()
                .map(|g| {
                    (
                        g.clone(),
                        rows.iter()
                            .filter(|r| r.graph == g)
                            .map(|r| (*r).clone())
                            .collect::<Vec<Row>>(),
                    )
                })
                .collect::<Vec<_>>()
        };
        let mut removed: Vec<&Row> = state.removed.iter().collect();
        removed.sort_by(|a, b| {
            (&a.graph, &a.subject, &a.predicate, &a.object).cmp(&(
                &b.graph,
                &b.subject,
                &b.predicate,
                &b.object,
            ))
        });
        for (g, rows) in by_graph(removed) {
            changes.push(Change::Remove(g, rows));
        }
        for (g, rows) in by_graph(state.added.iter().collect()) {
            changes.push(Change::Add(g, rows));
        }
        Ok(changes)
    }
}

impl Source for Overlay<'_> {
    fn described(&self, text: &str, update: bool) -> Result<crate::source::Described, SourceError> {
        self.inner.described(text, update)
    }

    fn page(
        &self,
        pattern: &Pattern,
        cursor: Option<&str>,
        limit: u64,
    ) -> Result<Page, SourceError> {
        let added = |state: &State| {
            state
                .added
                .iter()
                .filter(|r| matches(pattern, r))
                .cloned()
                .collect::<Vec<Row>>()
        };
        if cursor == Some(ADDED) {
            return Ok((added(&*self.state()?), None));
        }
        // a cleared graph: the source has nothing to show, only the additions count
        let hidden = {
            let state = self.state()?;
            match &pattern.graph {
                GraphFilter::Default => state.cleared.contains(&None),
                GraphFilter::Named(g) => state.cleared.contains(&Some(g.clone())),
                GraphFilter::Any => false,
            }
        };
        let (rows, next) = if hidden {
            (Vec::new(), None)
        } else {
            self.inner.page(pattern, cursor, limit)?
        };
        let state = self.state()?;
        let shown: Vec<Row> = rows
            .into_iter()
            .filter(|r| !state.removed.contains(r) && !state.cleared.contains(&r.graph))
            .collect();
        let next = match next {
            Some(cursor) => Some(cursor),
            None => state
                .added
                .iter()
                .any(|r| matches(pattern, r))
                .then(|| ADDED.to_owned()),
        };
        Ok((shown, next))
    }

    fn graphs(&self) -> Result<Vec<String>, SourceError> {
        let stored = self.inner.graphs()?;
        let state = self.state()?;
        let mut names: BTreeSet<String> = stored
            .into_iter()
            .filter(|g| !state.dropped.contains(g))
            .collect();
        names.extend(state.created.iter().cloned());
        names.extend(state.added.iter().filter_map(|r| r.graph.clone()));
        Ok(names.into_iter().collect())
    }

    // (a graph the update creates is born with the exact key: only the source's graphs count)
    fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
        self.inner.loose_graphs()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::source::Memory;

    fn row(graph: Option<&str>, s: &str, o: &str) -> Row {
        Row {
            graph: graph.map(str::to_owned),
            subject: s.into(),
            predicate: "<e:p>".into(),
            object: o.into(),
        }
    }

    fn all(graph: GraphFilter) -> Pattern {
        Pattern {
            graph,
            subject: None,
            predicate: None,
            object: None,
        }
    }

    fn read(source: &dyn Source, pattern: &Pattern) -> Vec<String> {
        let mut found = Vec::new();
        let mut cursor: Option<String> = None;
        loop {
            let (rows, next) = source.page(pattern, cursor.as_deref(), 1).unwrap();
            found.extend(
                rows.into_iter()
                    .map(|r| format!("{} {}", r.subject, r.object)),
            );
            match next {
                Some(c) => cursor = Some(c),
                None => break,
            }
        }
        found.sort();
        found
    }

    fn sample() -> Memory {
        Memory::new(&[
            (None, "<e:a>", "<e:p>", "\"1\""),
            (None, "<e:b>", "<e:p>", "\"2\""),
            (Some("e:g"), "<e:c>", "<e:p>", "\"3\""),
        ])
    }

    #[test]
    fn what_is_removed_is_hidden_and_what_is_added_is_shown() {
        let memory = sample();
        let overlay = Overlay::new(&memory);
        overlay.remove(row(None, "<e:a>", "\"1\"")).unwrap();
        overlay.add(row(None, "<e:d>", "\"4\"")).unwrap();
        assert_eq!(
            read(&overlay, &all(GraphFilter::Default)),
            vec!["<e:b> \"2\"", "<e:d> \"4\""]
        );
        // the source has not changed
        assert_eq!(memory.dump().len(), 3);
        assert_eq!(
            overlay.changes().unwrap(),
            vec![
                Change::Remove(None, vec![row(None, "<e:a>", "\"1\"")]),
                Change::Add(None, vec![row(None, "<e:d>", "\"4\"")])
            ]
        );
    }

    #[test]
    fn adding_what_is_stored_or_removing_what_was_added_changes_nothing() {
        let memory = sample();
        let overlay = Overlay::new(&memory);
        overlay.add(row(None, "<e:a>", "\"1\"")).unwrap();
        overlay.add(row(None, "<e:d>", "\"4\"")).unwrap();
        overlay.add(row(None, "<e:d>", "\"4\"")).unwrap();
        overlay.remove(row(None, "<e:d>", "\"4\"")).unwrap();
        // removed then added again: the source's triple stays
        overlay.remove(row(None, "<e:b>", "\"2\"")).unwrap();
        overlay.add(row(None, "<e:b>", "\"2\"")).unwrap();
        assert_eq!(overlay.changes().unwrap(), Vec::new());
        assert_eq!(read(&overlay, &all(GraphFilter::Default)).len(), 2);
    }

    #[test]
    fn a_cleared_graph_shows_only_what_is_added_after() {
        let memory = sample();
        let overlay = Overlay::new(&memory);
        overlay.clear(None).unwrap();
        assert_eq!(
            read(&overlay, &all(GraphFilter::Default)),
            Vec::<String>::new()
        );
        assert_eq!(read(&overlay, &all(GraphFilter::Any)), vec!["<e:c> \"3\""]);
        overlay.add(row(None, "<e:a>", "\"1\"")).unwrap();
        assert_eq!(
            read(&overlay, &all(GraphFilter::Default)),
            vec!["<e:a> \"1\""]
        );
        assert_eq!(
            overlay.changes().unwrap(),
            vec![
                Change::Clear(None),
                Change::Add(None, vec![row(None, "<e:a>", "\"1\"")])
            ]
        );
    }

    /// Adding a batch does what adding the same triples one by one does: triples the source holds, duplicates within
    /// the batch, triples removed earlier (once, then twice), a cleared graph, triples already added. Only the number
    /// of calls changes: one per batch, instead of one per triple to ask about.
    #[test]
    fn adding_a_batch_does_what_adding_one_by_one_does_in_far_fewer_calls() {
        let rows = vec![
            row(None, "<e:a>", "\"1\""),
            row(None, "<e:n>", "\"1\""),
            row(None, "<e:n>", "\"1\""),
            row(None, "<e:a>", "\"1\""),
            row(None, "<e:b>", "\"2\""),
            row(None, "<e:b>", "\"2\""),
            row(Some("e:g"), "<e:c>", "\"3\""),
            row(Some("e:g"), "<e:x>", "\"9\""),
            row(Some("e:h"), "<e:y>", "\"8\""),
            row(None, "<e:m>", "\"5\""),
            row(None, "<e:m>", "\"5\""),
        ];
        // the state before: a held triple removed, a new triple removed, a cleared graph, a triple already added
        let prepare = |overlay: &Overlay<'_>| {
            overlay.remove(row(None, "<e:b>", "\"2\"")).unwrap();
            overlay.remove(row(None, "<e:m>", "\"5\"")).unwrap();
            overlay.clear(Some("e:g".into())).unwrap();
            overlay.add(row(Some("e:h"), "<e:y>", "\"8\"")).unwrap();
        };
        let (one, batch) = (sample(), sample());
        let (counted_one, counted_batch) = (
            crate::source::Counted::new(&one, false, Default::default()),
            crate::source::Counted::new(&batch, false, Default::default()),
        );
        let (by_one, by_batch) = (Overlay::new(&counted_one), Overlay::new(&counted_batch));
        prepare(&by_one);
        prepare(&by_batch);
        let (calls_one, calls_batch) = (counted_one.totals().0, counted_batch.totals().0);
        for row in rows.clone() {
            by_one.add(row).unwrap();
        }
        by_batch.add_all(rows).unwrap();
        // one by one: <e:a> twice, <e:n> once (then added), <e:b> and <e:m> on their second addition (the first brings
        // them back); as a batch: one call for all four
        assert_eq!(counted_one.totals().0 - calls_one, 5);
        assert_eq!(counted_batch.totals().0 - calls_batch, 1);
        assert_eq!(by_batch.changes().unwrap(), by_one.changes().unwrap());
        assert_eq!(
            read(&by_batch, &all(GraphFilter::Any)),
            read(&by_one, &all(GraphFilter::Any))
        );
        let expected = vec![
            Change::Clear(Some("e:g".into())),
            Change::Add(
                None,
                vec![row(None, "<e:n>", "\"1\""), row(None, "<e:m>", "\"5\"")],
            ),
            Change::Add(
                Some("e:g".into()),
                vec![
                    row(Some("e:g"), "<e:c>", "\"3\""),
                    row(Some("e:g"), "<e:x>", "\"9\""),
                ],
            ),
            Change::Add(Some("e:h".into()), vec![row(Some("e:h"), "<e:y>", "\"8\"")]),
        ];
        assert_eq!(by_batch.changes().unwrap(), expected);
    }

    /// A batch holds at most `HELD_ROWS` triples and `HELD_BYTES` bytes of terms: 25,000 new triples make three
    /// calls; three 5 MiB triples make three; a triple larger than the bound goes alone.
    #[test]
    fn a_batch_is_bounded_in_triples_and_in_bytes() {
        let memory = Memory::default();
        let counted = crate::source::Counted::new(&memory, false, Default::default());
        let overlay = Overlay::new(&counted);
        overlay
            .add_all(
                (0..25_000)
                    .map(|i| row(None, &format!("<e:s{i}>"), "\"v\""))
                    .collect(),
            )
            .unwrap();
        assert_eq!(counted.totals().0, 3);
        let long = |i: usize| {
            row(
                None,
                &format!("<e:l{i}>"),
                &format!("\"{}\"", "x".repeat(5 << 20)),
            )
        };
        overlay.add_all((0..3).map(long).collect()).unwrap();
        assert_eq!(counted.totals().0, 6);
        overlay
            .add_all(vec![row(
                None,
                "<e:big>",
                &format!("\"{}\"", "y".repeat(HELD_BYTES + 1)),
            )])
            .unwrap();
        assert_eq!(counted.totals().0, 7);
        match &overlay.changes().unwrap()[..] {
            [Change::Add(None, added)] => assert_eq!(added.len(), 25_004),
            other => panic!("{} changes", other.len()),
        }
    }

    /// A source that answers for fewer triples than asked makes the addition fail: nothing is added, and no triple
    /// is taken as held or as new without a response.
    #[test]
    fn a_source_that_answers_for_fewer_triples_fails_the_addition() {
        struct Short(Memory);
        impl Source for Short {
            fn page(
                &self,
                pattern: &Pattern,
                cursor: Option<&str>,
                limit: u64,
            ) -> Result<Page, SourceError> {
                self.0.page(pattern, cursor, limit)
            }
            fn held(&self, rows: &[Row]) -> Result<Vec<bool>, SourceError> {
                Ok(vec![false; rows.len() - 1])
            }
            fn graphs(&self) -> Result<Vec<String>, SourceError> {
                self.0.graphs()
            }
            fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
                self.0.loose_graphs()
            }
        }
        let short = Short(Memory::default());
        let overlay = Overlay::new(&short);
        let failed = overlay
            .add_all(vec![
                row(None, "<e:a>", "\"1\""),
                row(None, "<e:b>", "\"2\""),
            ])
            .unwrap_err();
        assert!(failed.0.contains("1 triples out of 2"), "{}", failed.0);
        assert_eq!(overlay.changes().unwrap(), Vec::new());
    }

    #[test]
    fn graphs_follow_what_is_created_dropped_and_added() {
        let memory = sample();
        let overlay = Overlay::new(&memory);
        overlay.create("e:new".into()).unwrap();
        overlay.add(row(Some("e:h"), "<e:x>", "\"9\"")).unwrap();
        assert_eq!(overlay.graphs().unwrap(), vec!["e:g", "e:h", "e:new"]);
        overlay.drop_graph("e:g".into()).unwrap();
        assert_eq!(overlay.graphs().unwrap(), vec!["e:h", "e:new"]);
        assert_eq!(
            read(&overlay, &all(GraphFilter::Named("e:g".into()))),
            Vec::<String>::new()
        );
        let changes = overlay.changes().unwrap();
        assert_eq!(changes[0], Change::Drop(Some("e:g".into())));
        assert_eq!(changes[1], Change::Create("e:new".into()));
        memory.apply(&changes).unwrap();
        assert_eq!(memory.graphs().unwrap(), vec!["e:h", "e:new"]);
        assert_eq!(memory.dump().len(), 3);
    }
}
