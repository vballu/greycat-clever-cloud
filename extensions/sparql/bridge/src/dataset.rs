//! Connects Oxigraph's SPARQL engine to a triple source.
//! The engine asks for the triples matching a pattern; the bridge reads them from the source, page by page.

use crate::source::{GraphFilter, Pattern, Row, Source, SourceError};
use oxrdf::Term;
use spareval::{InternalQuad, QueryableDataset};
use std::collections::VecDeque;
use std::str::FromStr;

/// Triples read per page: enough to limit round trips, not so many as to strain memory.
pub const PAGE: u64 = 10_000;

/// A source as the SPARQL engine sees it.
#[derive(Clone, Copy)]
pub struct Bridge<'a> {
    pub source: &'a dyn Source,
}

fn text(term: Option<&Term>) -> Option<String> {
    term.map(ToString::to_string)
}

fn parse(text: &str) -> Result<Term, SourceError> {
    Term::from_str(text).map_err(|e| {
        SourceError(format!(
            "the source returned an unreadable term: {text} ({e})"
        ))
    })
}

fn quad(row: Row) -> Result<InternalQuad<Term>, SourceError> {
    Ok(InternalQuad {
        subject: parse(&row.subject)?,
        predicate: parse(&row.predicate)?,
        object: parse(&row.object)?,
        graph_name: match row.graph {
            Some(g) => Some(parse(&format!("<{g}>"))?),
            None => None,
        },
    })
}

/// Reads the pages of a lookup one after another, as the engine asks for them.
struct Pages<'a> {
    source: &'a dyn Source,
    pattern: Pattern,
    /// What is left to read: the first page, the page after a cursor, or nothing more.
    next: Next,
    buffer: VecDeque<Row>,
}

enum Next {
    First,
    After(String),
    Done,
}

impl Iterator for Pages<'_> {
    type Item = Result<InternalQuad<Term>, SourceError>;

    fn next(&mut self) -> Option<Self::Item> {
        loop {
            if let Some(row) = self.buffer.pop_front() {
                return Some(quad(row));
            }
            let cursor = match &self.next {
                Next::First => None,
                Next::After(cursor) => Some(cursor.as_str()),
                Next::Done => return None,
            };
            match self.source.page(&self.pattern, cursor, PAGE) {
                Ok((rows, next)) => {
                    self.next = next.map_or(Next::Done, Next::After);
                    self.buffer = rows.into();
                }
                Err(e) => {
                    self.next = Next::Done;
                    return Some(Err(e));
                }
            }
        }
    }
}

impl<'a> QueryableDataset<'a> for Bridge<'a> {
    type InternalTerm = Term;
    type Error = SourceError;

    fn internal_quads_for_pattern(
        &self,
        subject: Option<&Term>,
        predicate: Option<&Term>,
        object: Option<&Term>,
        graph_name: Option<Option<&Term>>,
    ) -> impl Iterator<Item = Result<InternalQuad<Term>, SourceError>> + use<'a> {
        let graph = match graph_name {
            // the engine then asks for every graph, and sorts out what comes from the default graph itself
            None => Some(GraphFilter::Any),
            Some(None) => Some(GraphFilter::Default),
            Some(Some(Term::NamedNode(g))) => Some(GraphFilter::Named(g.as_str().to_owned())),
            // a graph has no name other than an IRI: nothing matches
            Some(Some(_)) => None,
        };
        // a subject that is a literal, or a predicate that is not an IRI: nothing matches
        let possible = !matches!(subject, Some(Term::Literal(_)))
            && !matches!(predicate, Some(Term::BlankNode(_) | Term::Literal(_)));
        let (next, graph) = match graph {
            Some(g) if possible => (Next::First, g),
            _ => (Next::Done, GraphFilter::Default),
        };
        Pages {
            source: self.source,
            pattern: Pattern {
                graph,
                subject: text(subject),
                predicate: text(predicate),
                object: text(object),
            },
            next,
            buffer: VecDeque::new(),
        }
    }

    fn internal_named_graphs(&self) -> impl Iterator<Item = Result<Term, SourceError>> + use<'a> {
        match self.source.graphs() {
            Ok(names) => names
                .into_iter()
                .map(|g| parse(&format!("<{g}>")))
                .collect::<Vec<_>>()
                .into_iter(),
            Err(e) => vec![Err(e)].into_iter(),
        }
    }

    fn contains_internal_graph_name(&self, graph_name: &Term) -> Result<bool, SourceError> {
        let Term::NamedNode(g) = graph_name else {
            return Ok(false);
        };
        Ok(self.source.graphs()?.iter().any(|name| name == g.as_str()))
    }

    fn internalize_term(&self, term: Term) -> Result<Term, SourceError> {
        Ok(term)
    }

    fn externalize_term(&self, term: Term) -> Result<Term, SourceError> {
        Ok(term)
    }
}
