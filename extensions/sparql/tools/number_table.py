"""Table of the engine's exact arithmetic, checked against reference values computed by Python's `decimal`.

The engine computes integers and decimals on their digits (`number.gcl`, type `SpNum`). This script writes
`server/src/sparql/number_table_test.gcl`: every operation on every pair of operands, with the value Python finds
by following the same rules.

The rules:
- sum, difference, product: exact, then rounded to 18 digits after the point, half to even;
- quotient: rounded the same way; dividing two integers gives a decimal; dividing by zero is an error;
- a result whose integer part has more than 40 digits is an error;
- two integers give an integer (sum, difference, product), otherwise the result is a decimal;
- FLOOR, CEIL, ROUND (half towards positive infinity, like `fn:round`), ABS and negation keep the type;
- ABS and negation only change the sign: no digit is rounded;
- a literal whose text does not have the form of its type (`"1.5"^^xsd:integer`, `"+-5"^^xsd:decimal`, `"1e"^^xsd:double`)
  is not a number: every operation and every comparison with it is an error, whatever the other operand;
- XML Schema whitespace at the edges of a number does not count: space, tab, line feed, carriage return;
  in the middle, or any other Unicode whitespace, and the text is not a number;
- an `xsd:double` or `xsd:float` written beyond the largest float is infinity, and below the smallest it is
  zero.

    uv run --no-project python number_table.py            writes the test file
    uv run --no-project python number_table.py --print    writes it to standard output

The file is not tracked by git: server/hooks/generate_tests.sh runs this script before every `bin/greycat test`
(scripts/build.sh, greycat step of scripts/verify.sh). It always writes the same text, byte for byte.
"""
import sys
from decimal import Decimal, getcontext, ROUND_HALF_EVEN, ROUND_FLOOR, ROUND_CEILING, ROUND_HALF_UP, ROUND_HALF_DOWN
from pathlib import Path

getcontext().prec = 400
FRACTION = Decimal(1).scaleb(-18)
WHOLE_MAX = 40
TARGET = Path(__file__).resolve().parent.parent / "server" / "src" / "sparql" / "number_table_test.gcl"

OPERANDS = [
    "0", "1", "-1", "2", "3", "7", "10", "-4", "0.1", "0.2", "-0.5", "2.5", "-2.5", "1.5", "0.49999999999999999", "9007199254740993.5",
    "9007199254740993.4", "3.14159265358979", "48.85837", "0.017453292519943295", "99999999999999999.9", "0.01", "123456789.123456789",
    "9223372036854775807", "9223372036854775809", "-9223372036854775808", "99999999999999999999", "99999999999999999998",
    "0.000000000000000001", "0.0000000015", "0.0000000025", "1234567890123456789012345678901234567890", "0.000000000000000000000000001",
    "1000000000000000000", "1000000000000000001", "1.1",
]


def is_integer(text):
    return "." not in text


def written(value, integer, as_is=False):
    """A result as the engine writes it, or None when it is an error. `as_is`: no digit is rounded."""
    if not integer and not as_is:
        value = value.quantize(FRACTION, rounding=ROUND_HALF_EVEN)
    digits = format(abs(value), "f")
    whole, _, part = digits.partition(".")
    if len(whole) > WHOLE_MAX:
        return None
    sign = "-" if value < 0 else ""
    if integer:
        return sign + whole
    part = part.rstrip("0") or "0"
    if whole == "0" and part == "0":
        sign = ""
    return f"{sign}{whole}.{part}"


def binary(op, a, b):
    x, y = Decimal(a), Decimal(b)
    integer = is_integer(a) and is_integer(b) and op != "/"
    if op == "+":
        return written(x + y, integer)
    if op == "-":
        return written(x - y, integer)
    if op == "*":
        return written(x * y, integer)
    if y == 0:
        return None
    return written(x / y, False)


def unary(name, a):
    x = Decimal(a)
    integer = is_integer(a)
    # the absolute value and negation only change the sign: every digit is kept
    if name == "ABS":
        return written(abs(x), integer, as_is=True)
    if name == "-":
        return written(-x, integer, as_is=True)
    if name == "FLOOR":
        return written(x.to_integral_value(rounding=ROUND_FLOOR), integer)
    if name == "CEIL":
        return written(x.to_integral_value(rounding=ROUND_CEILING), integer)
    # fn:round: to the nearest, half towards positive infinity
    return written(x.to_integral_value(rounding=ROUND_HALF_UP if x >= 0 else ROUND_HALF_DOWN), integer)


def compared(a, b):
    x, y = Decimal(a), Decimal(b)
    return "-1" if x < y else ("1" if x > y else "0")


# ---------------------------------------------------------------- doubles, xsd:float, comparisons across types
#
# The rules, those of XPath:
# - the result type is the wider of the two operands: double, else float, else decimal, else integer;
# - an xsd:float computation is done in single precision: each operand is first rounded to single precision, and so
#   is the result; an integer or a decimal goes through the nearest double;
# - a floating-point division by zero gives an infinity or "not a number"; negative zero keeps its sign;
# - a comparison is done in the wider type; "not a number" is neither equal to nor less than anything;
# - a float is written with the fewest digits that give its value back (15, 16 or 17 for a double, 1 to 9
#   for an xsd:float), without an exponent when its power of ten lies between -7 and 20.

import math
import struct

XSD = "http://www.w3.org/2001/XMLSchema#"


def f32(x):
    """The nearest 32-bit float."""
    if x != x or x in (math.inf, -math.inf):
        return x
    try:
        return struct.unpack("f", struct.pack("f", x))[0]
    except OverflowError:
        return math.copysign(math.inf, x)


def typed(kind, text):
    return f'"{text}"^^<{XSD}{kind}>'


# (SPARQL text, kind, text of the value)
FLOATS = [(typed("double", t), "double", t) for t in [
    "1.0e0", "-0e0", "0e0", "0.1e0", "2.5e0", "-2.5e0", "0.5e0", "-0.5e0", "1.5e300", "1.7976931348623157E308", "4503599627370497e0",
    "0.49999999999999994e0", "1e-7", "1e21", "123456.789e0", "INF", "-INF", "NaN", "3e0", "-7.25e0",
]] + [(typed("float", t), "float", t) for t in [
    "0.1", "0.2", "16777216", "16777217", "2.7", "-1", "2.5", "-0.5", "3.4028235e38", "1e-45", "-1e-60", "1e10", "0", "INF", "NaN", "0.3", "7",
]] + [(t, "decimal" if "." in t else "integer", t) for t in ["0.1", "0.2", "2.7", "16777217", "3", "-1", "0", "0.5", "10", "1.5"]]


def value_of(kind, text):
    if kind in ("integer", "decimal"):
        return Decimal(text)
    table = {"INF": math.inf, "+INF": math.inf, "-INF": -math.inf, "NaN": math.nan}
    x = table[text] if text in table else float(text)
    return f32(x) if kind == "float" else x


def wider(a, b):
    for kind in ("double", "float", "decimal", "integer"):
        if kind in (a, b):
            return kind


def shown_float(x, single):
    """A float as the engine writes it (`SpEngine::written`)."""
    if x != x:
        return "NaN"
    if x == math.inf:
        return "INF"
    if x == -math.inf:
        return "-INF"
    if x == 0:
        return "-0.0" if math.copysign(1.0, x) < 0 else "0.0"
    text = ""
    for digits in (range(0, 17) if single else range(14, 17)):
        text = "%.*e" % (digits, x)
        back = float(text)
        if (f32(back) if single else back) == x:
            break
    mantissa, _, power = text.partition("e")
    power = int(power)
    sign = "-" if mantissa.startswith("-") else ""
    digits = mantissa.lstrip("-").replace(".", "").rstrip("0") or "0"
    if power > 20 or power < -7:
        return f"{sign}{digits[0]}.{digits[1:] or '0'}E{power}"
    if power < 0:
        return f"{sign}0.{'0' * (-power - 1)}{digits}"
    if len(digits) <= power + 1:
        return f"{sign}{digits}{'0' * (power + 1 - len(digits))}.0"
    return f"{sign}{digits[:power + 1]}.{digits[power + 1:]}"


def float_binary(op, a, b):
    """(written value, type) of an operation where at least one operand is a float."""
    kind = wider(a[1], b[1])
    x, y = float(value_of(a[1], a[2])), float(value_of(b[1], b[2]))
    single = kind == "float"
    if single:
        x, y = f32(x), f32(y)
    if op == "+":
        r = x + y
    elif op == "-":
        r = x - y
    elif op == "*":
        r = x * y if not ((x == 0 and abs(y) == math.inf) or (y == 0 and abs(x) == math.inf)) else math.nan
    elif y == 0:
        r = math.nan if (x == 0 or x != x) else math.copysign(math.inf, math.copysign(1.0, x) * math.copysign(1.0, y))
    else:
        r = x / y
    if single:
        r = f32(r)
    return shown_float(r, single), kind


def float_compare(a, b):
    """(equal, less than) between two numbers of any kind."""
    kind = wider(a[1], b[1])
    x, y = value_of(a[1], a[2]), value_of(b[1], b[2])
    if kind in ("double", "float"):
        x, y = float(x), float(y)
        if kind == "float":
            x, y = f32(x), f32(y)
    return ("true" if x == y else "false"), ("true" if x < y else "false")


def float_unary(name, a):
    x = value_of(a[1], a[2])
    single = a[1] == "float"
    if name == "-":
        r = -x
    elif name == "ABS":
        r = abs(x)
    elif x != x or abs(x) == math.inf:
        r = x
    elif name == "FLOOR":
        r = math.copysign(float(math.floor(x)), x) if math.floor(x) == 0 else float(math.floor(x))
    elif name == "CEIL":
        r = math.copysign(float(math.ceil(x)), x) if math.ceil(x) == 0 else float(math.ceil(x))
    else:
        below = math.copysign(float(math.floor(x)), x) if math.floor(x) == 0 else float(math.floor(x))
        r = below + 1.0 if x - below >= 0.5 else below
        if r == 0 and x < 0:
            r = -0.0
    return shown_float(r, single)


def float_rows():
    """The cases involving at least one float: (expression, expected)."""
    out = []
    for a in FLOATS:
        if a[1] in ("double", "float"):
            for name in ["ABS", "-", "FLOOR", "CEIL", "ROUND"]:
                expr = f"-({a[0]})" if name == "-" else f"{name}({a[0]})"
                out.append((expr, float_unary(name, a)))
        for b in FLOATS:
            if a[1] not in ("double", "float") and b[1] not in ("double", "float"):
                continue
            for op in "+-*/":
                text, kind = float_binary(op, a, b)
                out.append((f"({a[0]}) {op} ({b[0]})", text))
                if op == "+":
                    out.append((f"STRAFTER(STR(DATATYPE(({a[0]}) + ({b[0]}))), '#')", kind))
            same, less = float_compare(a, b)
            out.append((f"({a[0]}) = ({b[0]})", same))
            out.append((f"({a[0]}) < ({b[0]})", less))
    return out


# ---------------------------------------------------------------- malformed numbers
#
# A literal whose text does not have the form of its type is not a number: every operation and every comparison
# with it is an error, whatever the other operand, and so whatever computation path the engine takes (two machine
# integers, two small decimals, the fixed-point sum, digits, floats). So `"1.5"^^xsd:integer + 0.5` is an error,
# even through the small-decimal path.
#
# The forms are those of XML Schema, written here as regular expressions, without reading anything from the engine.

import re

FORMS = {
    "integer": re.compile(r"[+-]?[0-9]+"),
    "decimal": re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)"),
    "double": re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?|[+-]?INF|NaN"),
}
FORMS["float"] = FORMS["double"]
WHOLE_TYPES = ["byte", "short", "int", "long", "unsignedByte", "unsignedShort", "unsignedInt", "unsignedLong",
               "nonNegativeInteger", "positiveInteger", "nonPositiveInteger", "negativeInteger"]
for _name in WHOLE_TYPES:
    FORMS[_name] = FORMS["integer"]


# The whitespace XML Schema removes at the edges of a number ("collapse" facet).
# The texts of this script are written as in a query: `\\t`, `\\n`, `\\r` and `\\uXXXX` are escapes there.
XML_SPACES = " \t\n\r"


def read_text(text):
    """The text as it reads, with its SPARQL escapes undone."""
    out = re.sub(r"\\u([0-9A-Fa-f]{4})", lambda m: chr(int(m.group(1), 16)), text)
    return out.replace("\\t", "\t").replace("\\n", "\n").replace("\\r", "\r")


def plain_text(text):
    """The text as read, without XML Schema whitespace at its edges."""
    return read_text(text).strip(XML_SPACES)


def well_formed(kind, text):
    """True when the text, with its edge whitespace removed, has the form of the type."""
    return FORMS[kind].fullmatch(plain_text(text)) is not None


# (type, text): none has the form of its type
MALFORMED = [("integer", t) for t in [
    "1.5", "1.", ".5", "1.0", "1e2", "1E2", "", " ", "abc", "+-5", "-+5", "++5", "--5", "1_000", "0x10", "1,5", "5-", "INF", "NaN",
    "+", "-", ".", "1 2", "12345678901234567890.5",
]] + [
    ("byte", "1.5"), ("long", "1e2"), ("unsignedInt", "+-5"), ("nonNegativeInteger", "1."), ("int", ""), ("short", "0.0"),
    ("positiveInteger", "++1"), ("negativeInteger", "-1.0"),
] + [("decimal", t) for t in [
    "1e2", "1.5E0", "1.2.3", "", "abc", "+-5", "-+5.0", "++5.0", "--0.5", "1_000.0", "INF", "-INF", "NaN", ".", "+", "-.", "1,5", "5.0-",
    "1 .5", "0x1.8", "123456789012345678.5e0",
]] + [("double", t) for t in [
    "1e", "e5", "1.2.3", "", "abc", "+-5e0", "-+5", "++INF", "+-INF", "-+INF", "--INF", "inf", "nan", "Infinity", "-NaN", "+NaN", "1e+",
    "1e5.5", "0x10", "1_0e0", ".", "+", "-", "1,5e0", "1e2e3", "--1", "1 e0", ".e1",
]] + [("float", t) for t in ["1e", "e5", "1.2.3", "", "abc", "+-5", "+-INF", "inf", "-NaN", "--1", "1e+", "."]] + [
    # a space in the middle, whitespace that is not XML Schema's, whitespace alone
    ("integer", "5\\n5"), ("integer", "\\n"), ("integer", "\\u00A05"), ("integer", "5\\u2003"), ("integer", "5\\u000B"), ("integer", "- 5"),
    ("integer", "\\t1.5\\n"), ("decimal", "5\\t.5"), ("decimal", "\\u00A05.0"), ("decimal", "\\r\\n"), ("double", "1\\te5"), ("double", "\\t"),
    ("double", "\\u00A01e0"), ("double", "1e\\n5"), ("double", "\\nINF x"), ("float", "1 e5"), ("float", "\\u20031.5"), ("byte", "1\\n2"),
    ("long", "\\u00A07"), ("unsignedInt", "\\n"),
    # an out-of-range exponent makes neither a decimal nor an integer
    ("decimal", "1e309"), ("integer", "1e309"), ("double", "1e309x"), ("float", "1e309e1"),
]

# the other operands: one per engine computation path
PARTNERS = [
    "2", "0.5", "99999999999999999.9", "99999999999999999999", typed("double", "1.5e0"), typed("float", "2.5"),
    typed("byte", "7"),
]

# (type, text): rare but valid forms; the engine must compute them
RARE = [
    ("integer", "+5"), ("integer", "05"), ("integer", " 5 "), ("integer", "-0"), ("long", "+5"), ("decimal", "+5"), ("decimal", "5."),
    ("decimal", ".5"), ("decimal", "+.5"), ("decimal", "-.5"), ("decimal", "-0.0"), ("decimal", " 2.50 "), ("double", "-0"),
    ("double", "+0"), ("double", "+5"), ("double", "5."), ("double", ".5e1"), ("double", "5.e0"), ("double", "+INF"), ("double", "-0.0"),
    ("double", "+1E2"), ("float", "-0"), ("float", "+2.5"), ("float", "-0e0"), ("float", "+INF"),
    # tab, line feed, carriage return at the edges, for each type
    ("integer", "5\\n"), ("integer", "\\t5"), ("integer", "\\r\\n 5 \\t"), ("integer", "\\n-7\\n"), ("integer", "\\n+05\\r"), ("long", "\\t5\\n"),
    ("byte", "\\n5"), ("unsignedInt", "5\\r\\n"), ("nonNegativeInteger", "\\t0\\t"), ("decimal", "\\t5.5"), ("decimal", "2.50\\n"),
    ("decimal", "\\r\\n-.5\\r\\n"), ("decimal", " \\n 5. \\n "), ("double", "\\r\\n 5e0 \\n"), ("double", "\\t-0\\n"), ("double", "\\nINF\\n"),
    ("double", "\\t+INF"), ("double", "1.5E1\\r"), ("float", "\\t2.5\\n"), ("float", "\\n-0e0"), ("float", "+INF\\r\\n"),
    # beyond the largest float, infinity; below the smallest, zero
    ("double", "1e309"), ("double", "-1e309"), ("double", "+1E400"), ("double", "1.7976931348623159e308"),
    ("double", "123456789012345678901234567890e300"), ("double", "1e99999999999999999999"), ("double", "-1e99999999999999999999"),
    ("double", "1e-400"), ("double", "-1e-400"), ("double", "1e-99999999999999999999"), ("double", "0e999"), ("double", "0.000001e310"),
    ("double", "\\n1e309\\n"), ("float", "1e309"), ("float", "-1e309"), ("float", "1e39"), ("float", "-3.5e38"), ("float", "3.4028236e38"),
    ("float", "1e-46"), ("float", "-1e-400"), ("float", "1e-45"),
]



def malformed_rows():
    """Every malformed number, against every operand and through every operation: an error everywhere."""
    out = []
    for kind, text in MALFORMED:
        bad = typed(kind, text)
        for name in ["ABS", "-", "+", "FLOOR", "CEIL", "ROUND"]:
            out.append((f"{name}({bad})", None))
        out.append((f"<{XSD}double>({bad})", None))
        out.append((f"<{XSD}integer>({bad})", None))
        out.append((f"ISNUMERIC({bad})", "false"))
        for good in PARTNERS:
            out.append((f"({bad}) + ({good})", None))
            out.append((f"({good}) * ({bad})", None))
            out.append((f"({bad}) - ({good})", None))
            out.append((f"({good}) - ({bad})", None))
            out.append((f"({bad}) / ({good})", None))
            out.append((f"({good}) / ({bad})", None))
            out.append((f"({bad}) < ({good})", None))
            out.append((f"({good}) < ({bad})", None))
            out.append((f"({bad}) = ({good})", None))
            out.append((f"({good}) != ({bad})", None))
            out.append((f"({bad}) >= ({good})", None))
    # two malformed numbers together: one of each type against all of them
    firsts = [typed(kind, text) for kind, text in [("integer", "1.5"), ("decimal", "1e2"), ("double", "1e"), ("float", "abc")]]
    for a in firsts:
        for kind, text in MALFORMED:
            b = typed(kind, text)
            if a != b:
                out.append((f"({a}) + ({b})", None))
                out.append((f"({a}) < ({b})", None))
    return out


def rare_rows():
    """The rare but valid forms: the value Python computes by reading them through their form."""
    out = []
    for kind, text in RARE:
        literal = typed(kind, text)
        plain = plain_text(text)
        out.append((f"ISNUMERIC({literal})", "true"))
        for other in ["2", "0.5"]:
            for op in "+-*/":
                if kind in ("double", "float"):
                    b = (other, "decimal" if "." in other else "integer", other)
                    out.append((f"({literal}) {op} ({other})", float_binary(op, (literal, kind, plain), b)[0]))
                    out.append((f"({other}) {op} ({literal})", float_binary(op, b, (literal, kind, plain))[0]))
                else:
                    integer = kind != "decimal" and is_integer(other) and op != "/"
                    x, y = Decimal(plain), Decimal(other)
                    value = {"+": x + y, "-": x - y, "*": x * y, "/": x / y}[op]
                    out.append((f"({literal}) {op} ({other})", written(value, integer)))
            x = value_of(kind, plain) if kind in ("double", "float") else Decimal(plain)
            y = Decimal(other)
            if kind in ("double", "float"):
                y = float(y)
            out.append((f"({literal}) < ({other})", "true" if x < y else "false"))
            out.append((f"({other}) <= ({literal})", "true" if y <= x else "false"))
    return out


def rows():
    out = []
    for a in OPERANDS:
        for name in ["ABS", "-", "FLOOR", "CEIL", "ROUND"]:
            expr = f"-({a})" if name == "-" else f"{name}({a})"
            out.append((expr, unary(name, a)))
        for b in OPERANDS:
            for op in "+-*/":
                out.append((f"({a}) {op} ({b})", binary(op, a, b)))
            out.append((f"IF(({a}) < ({b}), -1, IF(({a}) > ({b}), 1, 0))", compared(a, b)))
    return out


def source():
    table = rows() + float_rows() + malformed_rows() + rare_rows()
    lines = [
        "// Table of the exact arithmetic, checked against reference values computed by Python's `decimal`.",
        "// Written by `extensions/sparql/tools/number_table.py`: do not edit it by hand, run the script again.",
        "// The rules are in `number.gcl` and in the script. An expected error is written \"error\".",
        "",
        "fn number_values(exprs: Array<String>): Array<String> {",
        "    var b = Buffer {};",
        "    b.add(\"SELECT \");",
        "    for (var i = 0; i < exprs.size(); i++) {",
        "        b.add(\"(${exprs[i]} AS ?v${i}) \");",
        "    }",
        "    b.add(\"{}\");",
        "    var limits = SpLimits::of(60, 0);",
        "    var solutions = SpEngine::answer_headed(b.toString(), false, null, null, limits, \"\").solutions;",
        "    var out = Array<String> {};",
        "    for (var i = 0; i < exprs.size(); i++) {",
        "        var v = solutions[0].get(\"v${i}\");",
        "        if (v == null) {",
        "            out.add(\"error\");",
        "        } else {",
        "            out.add(SpEngine::lexical(v));",
        "        }",
        "    }",
        "    return out;",
        "}",
        "",
    ]
    size = 400
    for part in range(0, len(table), size):
        chunk = table[part:part + size]
        lines.append("@test")
        lines.append(f"fn test_the_exact_arithmetic_agrees_with_the_reference_{part // size}() {{")
        lines.append("    var cases = [")
        for expr, expected in chunk:
            lines.append("        [\"%s\", \"%s\"]," % (expr.replace("\\", "\\\\").replace('"', '\\"'), expected if expected is not None else "error"))
        lines.append("    ];")
        lines.append("    var exprs = Array<String> {};")
        lines.append("    for (var i = 0; i < cases.size(); i++) {")
        lines.append("        exprs.add(cases[i][0]);")
        lines.append("    }")
        lines.append("    var got = number_values(exprs);")
        lines.append("    var wrong = 0;")
        lines.append("    for (var i = 0; i < cases.size(); i++) {")
        lines.append("        if (got[i] != cases[i][1]) {")
        lines.append("            wrong = wrong + 1;")
        lines.append("            if (wrong <= 12) {")
        lines.append("                println(\"numbers: ${cases[i][0]} gives ${got[i]}, the reference is ${cases[i][1]}\");")
        lines.append("            }")
        lines.append("        }")
        lines.append("    }")
        lines.append(f"    println(\"numbers, part {part // size}: ${{cases.size()}} cases, ${{wrong}} mismatches\");")
        lines.append("    Assert::equals(wrong, 0);")
        lines.append("}")
        lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    if "--print" in sys.argv:
        print(source())
    else:
        TARGET.write_text(source())
        print(f"{len(rows())} exact cases, {len(float_rows())} float cases, {len(malformed_rows())} malformed-number cases and {len(rare_rows())} rare-form cases written to {TARGET}")
