"""The arithmetic table the script writes is always the same, and its rules are the ones stated.

The table (server/src/sparql/number_table_test.gcl) is not tracked by git: server/hooks/generate_tests.sh writes it
before every `bin/greycat test`.
"""
import subprocess
import sys

import number_table


def test_the_script_writes_the_same_table_every_time():
    """Two runs write the same text, byte for byte: the text of source()."""
    runs = [subprocess.run([sys.executable, number_table.__file__, "--print"], capture_output=True, text=True, check=True).stdout
            for _ in range(2)]
    assert runs[0] == runs[1] == number_table.source() + "\n"
    assert "test_the_exact_arithmetic_agrees_with_the_reference_0" in runs[0]


def test_the_rules_on_known_values():
    assert number_table.binary("*", "48.85837", "0.017453292519943295") == "0.852739423657621886"
    assert number_table.binary("+", "99999999999999999.9", "0.01") == "99999999999999999.91"
    assert number_table.binary("/", "10", "3.14159265358979") == "3.183098861837909997"
    assert number_table.binary("/", "1", "0") is None
    assert number_table.binary("-", "99999999999999999999", "99999999999999999998") == "1"
    assert number_table.binary("*", "0.0000000015", "0.000000001") == "0.000000000000000002"
    assert number_table.binary("*", "0.0000000025", "0.000000001") == "0.000000000000000002"
    assert number_table.binary("*", "1234567890123456789012345678901234567890", "10") is None
    assert number_table.unary("ROUND", "2.5") == "3.0" and number_table.unary("ROUND", "-2.5") == "-2.0"
    assert number_table.unary("ROUND", "0.49999999999999999") == "0.0"
    assert number_table.unary("FLOOR", "9007199254740993.5") == "9007199254740993.0"
    assert number_table.unary("CEIL", "-0.5") == "0.0"
    assert len(number_table.rows()) > 6000


def test_no_malformed_number_has_the_form_of_its_type():
    # the forms come from XML Schema, not from the engine
    for kind, text in number_table.MALFORMED:
        assert not number_table.well_formed(kind, text), (kind, text)
    for kind, text in number_table.RARE:
        assert number_table.well_formed(kind, text), (kind, text)
    kinds = {kind for kind, _ in number_table.MALFORMED}
    assert {"integer", "decimal", "double", "float", "byte", "long"} <= kinds
    # the known cases are there
    assert ("integer", "1.5") in number_table.MALFORMED and ("byte", "1.5") in number_table.MALFORMED
    assert ("integer", "1.") in number_table.MALFORMED
    assert ("double", "-0") in number_table.RARE and ("float", "-0") in number_table.RARE


def test_a_malformed_number_is_an_error_against_every_operand_and_through_every_operation():
    rows = number_table.malformed_rows()
    assert len(rows) > 8000
    table = dict(rows)
    bad = number_table.typed("integer", "1.5")
    # each engine computation path has its operand: integer, small decimal, long decimal, big integer, double, xsd:float, derived type
    assert len(number_table.PARTNERS) == 7
    for good in number_table.PARTNERS:
        assert table[f"({bad}) + ({good})"] is None
        assert table[f"({good}) / ({bad})"] is None
        assert table[f"({bad}) / ({good})"] is None
        assert table[f"({bad}) < ({good})"] is None
        assert table[f"({bad}) = ({good})"] is None
    assert table[f"ISNUMERIC({bad})"] == "false"
    # everything is an error, except ISNUMERIC, which answers false
    assert all(expected is None or (expr.startswith("ISNUMERIC(") and expected == "false") for expr, expected in rows)


def test_the_rare_forms_keep_their_value():
    typed = number_table.typed
    table = dict(number_table.rare_rows())
    assert table[f'({typed("integer", "+5")}) + (2)'] == "7"
    assert table[f'({typed("decimal", "5.")}) / (2)'] == "2.5"
    assert table[f'({typed("decimal", ".5")}) * (0.5)'] == "0.25"
    assert table[f'({typed("double", "-0")}) * (0.5)'] == "-0.0"
    assert table[f'(2) / ({typed("double", "-0")})'] == "-INF"
    assert table[f'(2) / ({typed("float", "-0")})'] == "-INF"
    assert table[f'({typed("double", "+INF")}) + (2)'] == "INF"
    assert table[f'ISNUMERIC({typed("double", "+INF")})'] == "true"


def test_xml_schema_whitespace_is_read_at_the_edges_only():
    # space, tab, line feed, carriage return at the edges; nothing else, and not in the middle
    typed = number_table.typed
    assert number_table.plain_text("\\r\\n 5 \\t") == "5" and number_table.plain_text("\\u00A05") == " 5"
    for kind, text in [("integer", "5\\n"), ("decimal", "\\t5.5"), ("double", "\\r\\n 5e0 \\n"), ("float", "\\t2.5\\n"), ("byte", "\\n5")]:
        assert (kind, text) in number_table.RARE and number_table.well_formed(kind, text), (kind, text)
    for kind, text in [("integer", "5\\n5"), ("integer", "\\u00A05"), ("integer", "\\n"), ("double", "1\\te5"), ("decimal", "5\\t.5")]:
        assert (kind, text) in number_table.MALFORMED and not number_table.well_formed(kind, text), (kind, text)
    table = dict(number_table.rare_rows())
    assert table[f'({typed("integer", "5\\n")}) + (2)'] == "7"
    assert table[f'({typed("decimal", "\\t5.5")}) * (2)'] == "11.0"
    assert table[f'({typed("double", "\\r\\n 5e0 \\n")}) / (2)'] == "2.5"
    assert table[f'(2) / ({typed("double", "\\t-0\\n")})'] == "-INF"
    assert table[f'({typed("integer", "\\n-7\\n")}) < (2)'] == "true"
    # the written table keeps the escapes: one backslash of the SPARQL text becomes two in GCL
    assert '[\"(\\"5\\\\n\\"^^<http://www.w3.org/2001/XMLSchema#integer>) + (2)\", \"7\"],' in number_table.source()


def test_a_float_beyond_its_range_is_infinity_or_zero():
    # XML Schema 1.1 gives infinity to a float written beyond the largest, and zero below the smallest
    typed = number_table.typed
    table = dict(number_table.rare_rows())
    assert table[f'ISNUMERIC({typed("double", "1e309")})'] == "true"
    assert table[f'({typed("double", "1e309")}) + (2)'] == "INF"
    assert table[f'({typed("double", "-1e309")}) * (0.5)'] == "-INF"
    assert table[f'(2) / ({typed("double", "1e309")})'] == "0.0"
    assert table[f'({typed("double", "1.7976931348623159e308")}) + (2)'] == "INF"
    assert table[f'({typed("double", "1e99999999999999999999")}) - (2)'] == "INF"
    assert table[f'({typed("double", "1e-400")}) + (2)'] == "2.0"
    assert table[f'(2) / ({typed("double", "-1e-400")})'] == "-INF"
    assert table[f'({typed("double", "0.000001e310")}) * (2)'] == "2.0E304"
    assert table[f'({typed("float", "1e39")}) + (2)'] == "INF"
    assert table[f'({typed("float", "-3.5e38")}) + (2)'] == "-INF"
    assert table[f'({typed("float", "1e-46")}) + (2)'] == "2.0"
    assert table[f'({typed("float", "1e309")}) < (2)'] == "false"
    # an exponent makes neither a decimal nor an integer, in range or not
    assert ("decimal", "1e309") in number_table.MALFORMED and ("integer", "1e309") in number_table.MALFORMED
    assert dict(number_table.malformed_rows())[f'({typed("decimal", "1e309")}) + (2)'] is None
