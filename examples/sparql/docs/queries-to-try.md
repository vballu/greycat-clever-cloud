# Queries to try

For anyone who has loaded EuroVoc and the French DBpedia (graphs `eurovoc` and `dbpedia`): queries to paste into the bridge, the Explorer or a standalone Oxigraph, to see what the data holds.

Each query names its graph, except X1. The word search (`urn:greycat:words`) exists in GreyCat only.
Rows may differ between engines when a query has a `LIMIT` without `ORDER BY`.
D2, D3, D5 and D8 can take a minute on a cold cache, then a few seconds: wait for the answer before sending the query again.

## EuroVoc

Concepts carry one label per language (`prefLabel`), and point to broader concepts (`broader`).

**E1. Labels of a concept in every language**

```sparql
SELECT ?lang ?label
WHERE { GRAPH <urn:graph:eurovoc> {
  <http://eurovoc.europa.eu/1000> <http://www.w3.org/2004/02/skos/core#prefLabel> ?label .
  BIND(LANG(?label) AS ?lang)
} }
ORDER BY ?lang
```

**E2. Everything known about a concept**

```sparql
SELECT ?p ?o
WHERE { GRAPH <urn:graph:eurovoc> { <http://eurovoc.europa.eu/1000> ?p ?o } }
LIMIT 200
```

**E3. Narrower concepts, with their French label**

```sparql
SELECT ?child ?label
WHERE { GRAPH <urn:graph:eurovoc> {
  ?child <http://www.w3.org/2004/02/skos/core#broader> <http://eurovoc.europa.eu/1000> .
  ?child <http://www.w3.org/2004/02/skos/core#prefLabel> ?label .
  FILTER(LANG(?label) = "fr")
} }
ORDER BY ?label
```

**E4. All the descendants of a concept**

Answers 20 descendants.

```sparql
SELECT (COUNT(DISTINCT ?c) AS ?descendants)
WHERE { GRAPH <urn:graph:eurovoc> {
  ?c <http://www.w3.org/2004/02/skos/core#broader>+ <http://eurovoc.europa.eu/1000>
} }
```

**E5. A concept by its exact label**

"agriculture" is an alternative label, so the query looks in `prefLabel|altLabel`.

```sparql
SELECT ?concept ?label
WHERE { GRAPH <urn:graph:eurovoc> {
  ?concept <http://www.w3.org/2004/02/skos/core#prefLabel>|<http://www.w3.org/2004/02/skos/core#altLabel> "agriculture"@fr .
  ?concept <http://www.w3.org/2004/02/skos/core#prefLabel> ?label .
  FILTER(LANG(?label) = "fr")
} }
```

**E6. Word search (GreyCat only)**

Oxigraph answers no row.

```sparql
SELECT ?concept ?label
WHERE { GRAPH <urn:graph:eurovoc> {
  ?concept <urn:greycat:words> "secteur agricole"@fr .
  ?concept <http://www.w3.org/2004/02/skos/core#prefLabel> ?label .
  FILTER(LANG(?label) = "fr")
} }
LIMIT 20
```

**E7. Concepts without an Irish translation**

Two concepts have no `ga` label.

```sparql
SELECT ?concept ?en
WHERE { GRAPH <urn:graph:eurovoc> {
  ?concept <http://www.w3.org/2004/02/skos/core#broader> <http://eurovoc.europa.eu/1048> .
  ?concept <http://www.w3.org/2004/02/skos/core#prefLabel> ?en .
  FILTER(LANG(?en) = "en")
  FILTER NOT EXISTS {
    ?concept <http://www.w3.org/2004/02/skos/core#prefLabel> ?ga .
    FILTER(LANG(?ga) = "ga")
  }
} }
```

## French DBpedia

Dump of 1 March 2022. Resources are under `http://fr.dbpedia.org/resource/`, properties under `http://dbpedia.org/ontology/`.

**D1. Everything known about Nantes**

```sparql
SELECT ?p ?o
WHERE { GRAPH <urn:graph:dbpedia> { <http://fr.dbpedia.org/resource/Nantes> ?p ?o } }
LIMIT 200
```

**D2. People born in Nantes, with their name**

```sparql
SELECT ?person ?name
WHERE { GRAPH <urn:graph:dbpedia> {
  ?person <http://dbpedia.org/ontology/birthPlace> <http://fr.dbpedia.org/resource/Nantes> .
  ?person <http://www.w3.org/2000/01/rdf-schema#label> ?name
} }
ORDER BY ?name
LIMIT 50
```

**D3. How many people were born in Nantes, Rennes and Lyon**

Answers Lyon 2,491, Nantes 1,137, Rennes 773.

```sparql
SELECT ?city (COUNT(?person) AS ?born)
WHERE { GRAPH <urn:graph:dbpedia> {
  VALUES ?city {
    <http://fr.dbpedia.org/resource/Nantes>
    <http://fr.dbpedia.org/resource/Rennes>
    <http://fr.dbpedia.org/resource/Lyon>
  }
  ?person <http://dbpedia.org/ontology/birthPlace> ?city
} }
GROUP BY ?city
ORDER BY DESC(?born)
```

**D4. Born in Nantes, with their place of death**

```sparql
SELECT ?name ?deathPlace
WHERE { GRAPH <urn:graph:dbpedia> {
  ?person <http://dbpedia.org/ontology/birthPlace> <http://fr.dbpedia.org/resource/Nantes> .
  ?person <http://www.w3.org/2000/01/rdf-schema#label> ?name .
  OPTIONAL { ?person <http://dbpedia.org/ontology/deathPlace> ?deathPlace }
} }
LIMIT 50
```

**D5. The types of the people born in Lyon**

```sparql
SELECT ?type (COUNT(*) AS ?n)
WHERE { GRAPH <urn:graph:dbpedia> {
  ?person <http://dbpedia.org/ontology/birthPlace> <http://fr.dbpedia.org/resource/Lyon> .
  ?person a ?type
} }
GROUP BY ?type
ORDER BY DESC(?n)
LIMIT 10
```

**D6. A few films**

```sparql
SELECT ?film ?title
WHERE { GRAPH <urn:graph:dbpedia> {
  ?film a <http://dbpedia.org/ontology/Film> .
  ?film <http://www.w3.org/2000/01/rdf-schema#label> ?title
} }
LIMIT 20
```

**D7. A resource by its exact label**

```sparql
SELECT ?s
WHERE { GRAPH <urn:graph:dbpedia> {
  ?s <http://www.w3.org/2000/01/rdf-schema#label> "Château des ducs de Bretagne"@fr
} }
```

**D8. Word search (GreyCat only)**

```sparql
SELECT ?s ?label
WHERE { GRAPH <urn:graph:dbpedia> {
  ?s <urn:greycat:words> "château loire"@fr .
  ?s <http://www.w3.org/2000/01/rdf-schema#label> ?label .
  FILTER(LANG(?label) = "fr")
} }
LIMIT 20
```

## Both graphs together

**X1. The graph a concept lives in**

Answers `urn:graph:eurovoc`.

```sparql
SELECT DISTINCT ?g
WHERE { GRAPH ?g { <http://eurovoc.europa.eu/1000> ?p ?o } }
```

**X2. One word in both datasets**

Answers the article `Agriculture` and `Catégorie:Agriculture`.

```sparql
SELECT ?concept ?resource
WHERE {
  GRAPH <urn:graph:eurovoc> { ?concept <http://www.w3.org/2004/02/skos/core#prefLabel>|<http://www.w3.org/2004/02/skos/core#altLabel> "agriculture"@fr }
  GRAPH <urn:graph:dbpedia> { ?resource <http://www.w3.org/2000/01/rdf-schema#label> "Agriculture"@fr }
}
```

## Writing your own queries

- Always name the graph: `GRAPH <urn:graph:eurovoc>` or `GRAPH <urn:graph:dbpedia>`.
- Start from a precise resource, such as `<http://fr.dbpedia.org/resource/Nantes>`.
- Put a `LIMIT`.
- Avoid any `COUNT` over the whole of DBpedia: count the triples with the Explorer function `stats`.
- Avoid a `CONTAINS` filter over every label of a graph.
- Avoid a join between two patterns without a precise resource.
- In the Explorer, send a slow query again: the cache has filled in the meantime.

## A query never to send to Oxigraph

Oxigraph has no time limit and would keep computing for everyone; GreyCat stops it at its deadline.

```sparql
SELECT (COUNT(*) AS ?n)
WHERE { GRAPH <urn:graph:dbpedia> {
  ?a <http://dbpedia.org/ontology/birthPlace> ?place .
  ?b <http://dbpedia.org/ontology/birthPlace> ?place
} }
```
