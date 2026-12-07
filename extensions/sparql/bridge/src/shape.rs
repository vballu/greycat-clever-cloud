//! The shape of a parsed query: its complexity and its depth, measured on the algebra.
//!
//! Oxigraph's engine does not stop during parsing or query planning: a short query can spend a long time there, as
//! planning grows much faster than the number of patterns on one subject. The bridge therefore measures the
//! query once it is parsed, and refuses one that exceeds its ceilings before any planning.
//!
//! The measurement works on the algebra, not on the text: it relies on no approximate reading of quotes, comments
//! or angle brackets, and no way of writing the query gets round it.
//!
//! Complexity points: 16 per triple pattern, 8 per path step, 1 per pattern or expression operator. The weights
//! follow the planning cost: patterns are what cost, not the operators of an expression.

use spargebra::GraphUpdateOperation;
use spargebra::algebra::{
    AggregateExpression, Expression, GraphPattern, OrderExpression, PropertyPathExpression,
};
use spargebra::{Query, Update};

const PATTERN: u64 = 16;
const STEP: u64 = 8;

#[derive(Default, Debug, Clone, Copy, PartialEq, Eq)]
pub struct Shape {
    pub points: u64,
    pub depth: usize,
    /// The query's `SERVICE` blocks outside any other `SERVICE` block: those joined with the rest, those written
    /// inside `EXISTS` (evaluated once per solution), and, among all of them, those named by a variable and those
    /// written inside `GRAPH`. Then the blocks written inside another block, except `SILENT` ones: an inner `SILENT`
    /// block is silenced (`federation::sent`), except inside `EXISTS`, where it is counted here.
    pub services: usize,
    pub services_tested: usize,
    pub services_by_variable: usize,
    pub services_in_graph: usize,
    pub services_nested: usize,
    /// The extension function calls written inside a `SERVICE` block, apart from the `xsd:` conversions and the
    /// bridge's word search. The block goes to the instance as written: a function that reaches out over the
    /// network would bounce it back to this bridge or into its private network.
    pub foreign_functions: usize,
    /// During the measurement: the number of `EXISTS`, `GRAPH` and `SERVICE` blocks open above the current pattern.
    in_exists: usize,
    in_graph: usize,
    in_service: usize,
}

/// The SPARQL 1.1 conversion functions (17.5, "XPath Constructor Functions"): the only functions of the xsd:
/// namespace allowed in a `SERVICE` block.
const CONVERSIONS: [&str; 7] = [
    "string", "boolean", "integer", "decimal", "float", "double", "dateTime",
];

impl Shape {
    fn at(&mut self, depth: usize, points: u64) {
        self.points += points;
        self.depth = self.depth.max(depth);
    }

    fn path(&mut self, path: &PropertyPathExpression, depth: usize) {
        self.at(depth, STEP);
        match path {
            PropertyPathExpression::NamedNode(_)
            | PropertyPathExpression::NegatedPropertySet(_) => {}
            PropertyPathExpression::Reverse(inner)
            | PropertyPathExpression::ZeroOrMore(inner)
            | PropertyPathExpression::OneOrMore(inner)
            | PropertyPathExpression::ZeroOrOne(inner) => {
                self.path(inner, depth + 1);
            }
            PropertyPathExpression::Sequence(left, right)
            | PropertyPathExpression::Alternative(left, right) => {
                self.path(left, depth + 1);
                self.path(right, depth + 1);
            }
        }
    }

    fn expression(&mut self, expression: &Expression, depth: usize) {
        self.at(depth, 1);
        match expression {
            Expression::NamedNode(_)
            | Expression::Literal(_)
            | Expression::Variable(_)
            | Expression::Bound(_) => {}
            Expression::Or(left, right)
            | Expression::And(left, right)
            | Expression::Equal(left, right)
            | Expression::SameTerm(left, right)
            | Expression::Greater(left, right)
            | Expression::GreaterOrEqual(left, right)
            | Expression::Less(left, right)
            | Expression::LessOrEqual(left, right)
            | Expression::Add(left, right)
            | Expression::Subtract(left, right)
            | Expression::Multiply(left, right)
            | Expression::Divide(left, right) => {
                self.expression(left, depth + 1);
                self.expression(right, depth + 1);
            }
            Expression::UnaryPlus(inner)
            | Expression::UnaryMinus(inner)
            | Expression::Not(inner) => self.expression(inner, depth + 1),
            Expression::Exists(pattern) => {
                self.in_exists += 1;
                self.pattern(pattern, depth + 1);
                self.in_exists -= 1;
            }
            Expression::If(test, yes, no) => {
                self.expression(test, depth + 1);
                self.expression(yes, depth + 1);
                self.expression(no, depth + 1);
            }
            Expression::In(first, others) => {
                self.expression(first, depth + 1);
                for other in others {
                    self.expression(other, depth + 1);
                }
            }
            Expression::Coalesce(all) | Expression::FunctionCall(_, all) => {
                if let Expression::FunctionCall(spargebra::algebra::Function::Custom(name), _) =
                    expression
                {
                    self.foreign(name.as_str());
                }
                for one in all {
                    self.expression(one, depth + 1);
                }
            }
        }
    }

    fn pattern(&mut self, pattern: &GraphPattern, depth: usize) {
        self.at(depth, 1);
        match pattern {
            GraphPattern::Bgp { patterns } => self.at(depth, PATTERN * patterns.len() as u64),
            GraphPattern::Path { path, .. } => {
                self.at(depth, PATTERN);
                self.path(path, depth + 1);
            }
            GraphPattern::Join { left, right }
            | GraphPattern::Lateral { left, right }
            | GraphPattern::Union { left, right }
            | GraphPattern::Minus { left, right } => {
                self.pattern(left, depth + 1);
                self.pattern(right, depth + 1);
            }
            GraphPattern::LeftJoin {
                left,
                right,
                expression,
            } => {
                self.pattern(left, depth + 1);
                self.pattern(right, depth + 1);
                if let Some(expression) = expression {
                    self.expression(expression, depth + 1);
                }
            }
            GraphPattern::Filter { expr, inner } => {
                self.expression(expr, depth + 1);
                self.pattern(inner, depth + 1);
            }
            GraphPattern::Extend {
                inner, expression, ..
            } => {
                self.expression(expression, depth + 1);
                self.pattern(inner, depth + 1);
            }
            GraphPattern::Values { .. } => {}
            GraphPattern::OrderBy { inner, expression } => {
                for order in expression {
                    let (OrderExpression::Asc(by) | OrderExpression::Desc(by)) = order;
                    self.expression(by, depth + 1);
                }
                self.pattern(inner, depth + 1);
            }
            GraphPattern::Group {
                inner, aggregates, ..
            } => {
                for (_, aggregate) in aggregates {
                    self.at(depth + 1, 1);
                    if let AggregateExpression::FunctionCall { expr, .. } = aggregate {
                        self.expression(expr, depth + 2);
                    }
                }
                self.pattern(inner, depth + 1);
            }
            GraphPattern::Graph { inner, .. } => {
                self.in_graph += 1;
                self.pattern(inner, depth + 1);
                self.in_graph -= 1;
            }
            GraphPattern::Project { inner, .. }
            | GraphPattern::Distinct { inner }
            | GraphPattern::Reduced { inner }
            | GraphPattern::Slice { inner, .. } => self.pattern(inner, depth + 1),
            GraphPattern::Service {
                name,
                inner,
                silent,
            } => {
                if self.in_service == 0 {
                    self.services_by_variable += usize::from(matches!(
                        name,
                        spargebra::term::NamedNodePattern::Variable(_)
                    ));
                    self.services_in_graph += usize::from(self.in_graph > 0);
                    if self.in_exists > 0 {
                        self.services_tested += 1
                    } else {
                        self.services += 1
                    }
                } else if !*silent || self.in_exists > 0 {
                    self.services_nested += 1;
                }
                self.in_service += 1;
                self.pattern(inner, depth + 1);
                self.in_service -= 1;
            }
        }
    }

    fn foreign(&mut self, name: &str) {
        // Only the standard conversion functions (SPARQL 1.1, 17.5) pass, compared exactly: not every name in the
        // xsd: namespace passes (`xsd:http_get(…)` would be sent as written).
        let known = name
            .strip_prefix("http://www.w3.org/2001/XMLSchema#")
            .is_some_and(|local| CONVERSIONS.contains(&local))
            || name == crate::protocol::WORDS_FUNCTION;
        self.foreign_functions += usize::from(self.in_service > 0 && !known);
    }

    pub fn of_query(query: &Query) -> Shape {
        let mut shape = Shape::default();
        match query {
            Query::Select { pattern, .. }
            | Query::Describe { pattern, .. }
            | Query::Ask { pattern, .. } => shape.pattern(pattern, 1),
            Query::Construct {
                template, pattern, ..
            } => {
                shape.at(1, template.len() as u64);
                shape.pattern(pattern, 1);
            }
        }
        shape
    }

    /// The triples of `INSERT DATA` and `DELETE DATA` do not count: they are data, not patterns.
    pub fn of_update(update: &Update) -> Shape {
        let mut shape = Shape::default();
        for operation in &update.operations {
            shape.at(1, 1);
            if let GraphUpdateOperation::DeleteInsert {
                delete,
                insert,
                pattern,
                ..
            } = operation
            {
                shape.at(1, (delete.len() + insert.len()) as u64);
                shape.pattern(pattern, 1);
            }
        }
        shape
    }

    /// The reason for the refusal, if the shape exceeds a ceiling. A ceiling of 0 is switched off.
    pub fn over(&self, points_max: u64, depth_max: usize) -> Option<String> {
        if points_max > 0 && self.points > points_max {
            return Some(format!(
                "query too complex: {} points, the ceiling is {points_max} (BRIDGE_QUERY_COMPLEXITY_MAX; 16 points per triple pattern, 8 per path step, 1 per operator)",
                self.points
            ));
        }
        if depth_max > 0 && self.depth > depth_max {
            return Some(format!(
                "query tree {} levels high, the ceiling is {depth_max} (BRIDGE_QUERY_TREE_HEIGHT_MAX)",
                self.depth
            ));
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::{CONVERSIONS, Shape};
    use spargebra::SparqlParser;

    /// Parses and measures on a thread with a worker's stack: a test thread's stack is too small for the deep
    /// shapes of these tests.
    fn deep<T: Send + 'static>(work: impl FnOnce() -> T + Send + 'static) -> T {
        std::thread::Builder::new()
            .stack_size(crate::WORKER_STACK)
            .spawn(work)
            .unwrap()
            .join()
            .unwrap()
    }

    fn query(text: &str) -> Shape {
        let text = text.to_owned();
        deep(move || Shape::of_query(&SparqlParser::new().parse_query(&text).unwrap()))
    }

    #[test]
    fn patterns_weigh_more_than_operators() {
        let one = query("SELECT * { ?s ?p ?o }");
        let ten = query(&format!("SELECT * {{ {} }}", "?s ?p ?o . ".repeat(10)));
        assert_eq!(ten.points - one.points, 144);
        assert!(query("ASK {}").points < 5);
        // a long list of conditions stays under the default ceiling: it is not what costs
        let listed = query(&format!(
            "SELECT * {{ ?s ?p ?o FILTER({}) }}",
            vec!["?o = 1"; 300].join(" || ")
        ));
        assert!(listed.over(2000, 0).is_none(), "{listed:?}");
        // the rows of a VALUES block are data: they do not count
        let values = query(&format!(
            "SELECT * {{ VALUES ?a {{ {} }} }}",
            "1 ".repeat(5000)
        ));
        assert!(values.points < 10, "{values:?}");
    }

    /// These flat shapes would get past a nesting counter that works on the text.
    #[test]
    fn flat_forms_are_measured_whatever_their_writing() {
        let unions = query(&format!(
            "SELECT * {{ {} }}",
            vec!["{}"; 2000].join(" UNION ")
        ));
        assert!(unions.points >= 2000 && unions.depth >= 1000, "{unions:?}");
        let sums = query(&format!(
            "SELECT ({} AS ?x) {{}}",
            vec!["1"; 2000].join("+")
        ));
        assert!(sums.points >= 2000, "{sums:?}");
        let steps = query(&format!(
            "SELECT * {{ ?s {} ?o }}",
            vec!["<http://example.org/p>"; 500].join("/")
        ));
        assert!(steps.points >= 4000, "{steps:?}");
        // an angle bracket that opens no IRI, a comment that opens a quote: the depth is seen all the same
        let nested = format!(
            "{}{{ ?s ?p ?o }}{}",
            "{SELECT * ".repeat(300),
            "}".repeat(300)
        );
        let plain = query(&format!("SELECT * {{ {nested} }}"));
        let hidden = query(&format!("SELECT * {{ FILTER(1<2){nested} }}"));
        let commented = query(&format!("SELECT * {{ #'<\"\n{nested} }}"));
        assert!(plain.depth >= 300, "{plain:?}");
        assert!(
            hidden.depth >= plain.depth && commented.depth == plain.depth,
            "{hidden:?} {commented:?}"
        );
    }

    #[test]
    fn a_shape_over_a_ceiling_is_refused_with_the_name_of_the_setting() {
        let star = query(&format!(
            "SELECT * {{ {} }}",
            (0..200)
                .map(|i| format!("?s <http://example.org/p{i}> ?o{i} . "))
                .collect::<String>()
        ));
        assert!(
            star.over(2000, 200)
                .unwrap()
                .contains("BRIDGE_QUERY_COMPLEXITY_MAX")
        );
        assert!(star.over(0, 0).is_none());
        let nested = query(&format!(
            "SELECT * {{ {}{{ ?s ?p ?o }}{} }}",
            "{SELECT * ".repeat(300),
            "}".repeat(300)
        ));
        assert!(
            nested
                .over(100_000, 200)
                .unwrap()
                .contains("BRIDGE_QUERY_TREE_HEIGHT_MAX")
        );
        let update = Shape::of_update(
            &SparqlParser::new()
                .parse_update(&format!(
                    "INSERT DATA {{ {} }}",
                    (0..5000)
                        .map(|i| format!("<http://example.org/s{i}> <http://example.org/p> {i} . "))
                        .collect::<String>()
                ))
                .unwrap(),
        );
        assert!(update.over(2000, 200).is_none(), "{update:?}");
    }

    /// SERVICE blocks are counted on the algebra: where they are, and how they are named.
    #[test]
    fn the_service_blocks_are_counted_where_they_are() {
        let counted = |text: &str| {
            let shape = query(text);
            (
                shape.services,
                shape.services_tested,
                shape.services_by_variable,
            )
        };
        assert_eq!(query("SELECT * { GRAPH ?g { ?s ?p ?o { SERVICE <http://a/> { ?s ?p ?o } } } SERVICE <http://b/> { ?s ?p ?o } }").services_in_graph, 1);
        assert_eq!(
            query(
                "SELECT * { GRAPH ?g { ?s ?p ?o } SERVICE <http://b/> { GRAPH ?h { ?s ?p ?o } } }"
            )
            .services_in_graph,
            0
        );
        // a block inside a block, even deep inside an OPTIONAL or an EXISTS of the block
        assert_eq!(
            query("SELECT * { SERVICE <http://a/> { ?s ?p ?o } SERVICE <http://b/> { ?s ?p ?o } }")
                .services_nested,
            0
        );
        assert_eq!(query("SELECT * { SERVICE <http://a/> { ?s ?p ?o OPTIONAL { SERVICE <http://b/> { ?s ?p ?o } } } }").services_nested, 1);
        assert_eq!(query("SELECT * { SERVICE <http://a/> { ?s ?p ?o FILTER EXISTS { SERVICE SILENT <http://b/> { ?s ?p ?o } } } }").services_nested, 1);
        // an inner SILENT block is silenced, not refused; a block inside it that is not SILENT is refused
        assert_eq!(query("SELECT * { SERVICE <http://a/> { ?s ?p ?o OPTIONAL { SERVICE SILENT <http://b/> { ?s ?p ?o } } } }").services_nested, 0);
        assert_eq!(query("SELECT * { SERVICE <http://a/> { SERVICE SILENT <http://b/> { SERVICE <http://c/> { ?s ?p ?o } } } }").services_nested, 1);
        assert_eq!(counted("SELECT * { ?s ?p ?o }"), (0, 0, 0));
        assert_eq!(
            counted(
                "SELECT * { SERVICE <http://a/> { ?s ?p ?o SERVICE ?x { ?o ?q ?r } } OPTIONAL { SERVICE SILENT <http://b/> { ?s ?p ?t } } }"
            ),
            (2, 0, 0)
        );
        assert_eq!(
            counted(
                "SELECT * { ?s ?p ?o FILTER EXISTS { SERVICE <http://a/> { ?s ?p ?o } } { SELECT * { SERVICE ?x { ?a ?b ?c } } } }"
            ),
            (1, 1, 1)
        );
        assert_eq!(
            counted("SELECT * { ?s ?p ?o MINUS { SERVICE <http://a/> { ?s ?p ?o } } }"),
            (1, 0, 0)
        );
        // an extension function inside a block counts, not one outside any block
        let foreign = |text: &str| query(text).foreign_functions;
        assert_eq!(
            foreign(
                "SELECT * { SERVICE <http://a/> { ?s ?p ?o BIND(<http://www.openlinksw.com/schemas/bif#http_get>(\"http://x/\") AS ?r) } }"
            ),
            1
        );
        assert_eq!(
            foreign(
                "SELECT * { SERVICE <http://a/> { SELECT ?s (SAMPLE(<http://example.org/f>(?o)) AS ?m) { ?s ?p ?o } GROUP BY ?s } }"
            ),
            1
        );
        assert_eq!(
            foreign(
                "SELECT * { ?s ?p ?o FILTER(<http://example.org/f>(?o)) SERVICE <http://a/> { ?s ?p ?o FILTER(<http://www.w3.org/2001/XMLSchema#integer>(?o) > 1 && <urn:greycat:contains>(?o, \"a\") && STRLEN(?o) > 0) } }"
            ),
            0
        );
        // the seven standard conversions pass, and no other name of the xsd: namespace does
        for conversion in CONVERSIONS {
            assert_eq!(
                foreign(&format!(
                    "SELECT * {{ SERVICE <http://a/> {{ ?s ?p ?o BIND(<http://www.w3.org/2001/XMLSchema#{conversion}>(?o) AS ?c) }} }}"
                )),
                0,
                "{conversion}"
            );
        }
        for odd in [
            "http_get",
            "date",
            "Integer",
            "integer2",
            "",
            "dateTimeStamp",
        ] {
            assert_eq!(
                foreign(&format!(
                    "SELECT * {{ SERVICE <http://a/> {{ ?s ?p ?o BIND(<http://www.w3.org/2001/XMLSchema#{odd}>(?o) AS ?c) }} }}"
                )),
                1,
                "{odd}"
            );
        }
    }
}
