"""Controlled expression language for calculated metrics (brief Section 2.2).

Admins write e.g. ``clicks / impressions`` or
``CASE WHEN sessions > 0 THEN pageviews / sessions ELSE 0 END``.

Rules:
- Identifiers must resolve to non-calculated metric columns of the same
  endpoint (each is emitted wrapped in its configured aggregation, so
  ``clicks/impressions`` becomes ``SAFE_DIVIDE(SUM(clicks), SUM(impressions))``).
- Allowed constructs: + - * /, parentheses, SAFE_DIVIDE, COALESCE, NULLIF,
  CASE WHEN ... THEN ... [ELSE ...] END, comparison operators, numeric and
  single-quoted string literals. Nothing else — extend deliberately.
- Division is ALWAYS emitted as SAFE_DIVIDE(a, b).

Validated at save time (parse errors surfaced to the admin UI) and re-validated
at query-build time (belt and braces).
"""
from __future__ import annotations

import re
from dataclasses import dataclass


class ExpressionError(ValueError):
    """Raised when an expression fails to parse or validate."""


ALLOWED_FUNCTIONS = {"SAFE_DIVIDE", "COALESCE", "NULLIF"}
_COMPARISON_OPS = {"=", "!=", "<>", "<", "<=", ">", ">="}
_KEYWORDS = {"CASE", "WHEN", "THEN", "ELSE", "END"}

_TOKEN_RE = re.compile(
    r"""\s*(?:
        (?P<number>\d+(?:\.\d+)?)
      | (?P<string>'(?:[^']|'')*')
      | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
      | (?P<op><=|>=|!=|<>|[=<>+\-*/(),])
    )""",
    re.VERBOSE,
)


@dataclass
class _Tok:
    kind: str  # number|string|ident|op|keyword|func
    value: str


def _tokenize(text: str) -> list[_Tok]:
    tokens: list[_Tok] = []
    pos = 0
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            remainder = text[pos:].strip()
            if not remainder:
                break
            raise ExpressionError(f"Unexpected character at position {pos}: {remainder[:10]!r}")
        pos = m.end()
        if m.group("number"):
            tokens.append(_Tok("number", m.group("number")))
        elif m.group("string"):
            tokens.append(_Tok("string", m.group("string")))
        elif m.group("ident"):
            word = m.group("ident")
            if word.upper() in _KEYWORDS:
                tokens.append(_Tok("keyword", word.upper()))
            else:
                tokens.append(_Tok("ident", word))
        else:
            tokens.append(_Tok("op", m.group("op")))
    return tokens


# --- AST ---
@dataclass
class Num:
    value: str


@dataclass
class Str:
    value: str  # raw quoted literal, quotes doubled inside


@dataclass
class Col:
    name: str


@dataclass
class Unary:
    op: str
    operand: object


@dataclass
class BinOp:
    op: str
    left: object
    right: object


@dataclass
class Func:
    name: str
    args: list


@dataclass
class Case:
    whens: list[tuple[object, object]]
    else_: object | None


class _Parser:
    def __init__(self, tokens: list[_Tok]):
        self.tokens = tokens
        self.i = 0

    def peek(self) -> _Tok | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def next(self) -> _Tok:
        tok = self.peek()
        if tok is None:
            raise ExpressionError("Unexpected end of expression.")
        self.i += 1
        return tok

    def expect_op(self, op: str) -> None:
        tok = self.next()
        if tok.kind != "op" or tok.value != op:
            raise ExpressionError(f"Expected {op!r}, found {tok.value!r}.")

    def expect_keyword(self, kw: str) -> None:
        tok = self.next()
        if tok.kind != "keyword" or tok.value != kw:
            raise ExpressionError(f"Expected {kw}, found {tok.value!r}.")

    def parse(self) -> object:
        node = self.comparison()
        if self.peek() is not None:
            raise ExpressionError(f"Unexpected trailing input: {self.peek().value!r}.")
        return node

    def comparison(self) -> object:
        left = self.additive()
        tok = self.peek()
        if tok and tok.kind == "op" and tok.value in _COMPARISON_OPS:
            op = self.next().value
            right = self.additive()
            return BinOp("!=" if op == "<>" else op, left, right)
        return left

    def additive(self) -> object:
        node = self.multiplicative()
        while (tok := self.peek()) and tok.kind == "op" and tok.value in ("+", "-"):
            op = self.next().value
            node = BinOp(op, node, self.multiplicative())
        return node

    def multiplicative(self) -> object:
        node = self.unary()
        while (tok := self.peek()) and tok.kind == "op" and tok.value in ("*", "/"):
            op = self.next().value
            node = BinOp(op, node, self.unary())
        return node

    def unary(self) -> object:
        tok = self.peek()
        if tok and tok.kind == "op" and tok.value == "-":
            self.next()
            return Unary("-", self.unary())
        return self.primary()

    def primary(self) -> object:
        tok = self.next()
        if tok.kind == "number":
            return Num(tok.value)
        if tok.kind == "string":
            return Str(tok.value)
        if tok.kind == "keyword":
            if tok.value == "CASE":
                return self.case_expr()
            raise ExpressionError(f"Unexpected keyword {tok.value}.")
        if tok.kind == "ident":
            nxt = self.peek()
            if nxt and nxt.kind == "op" and nxt.value == "(":
                fname = tok.value.upper()
                if fname not in ALLOWED_FUNCTIONS:
                    raise ExpressionError(
                        f"Function {tok.value!r} is not allowed. "
                        f"Allowed: {', '.join(sorted(ALLOWED_FUNCTIONS))}."
                    )
                self.next()  # consume '('
                args = [self.comparison()]
                while (t := self.peek()) and t.kind == "op" and t.value == ",":
                    self.next()
                    args.append(self.comparison())
                self.expect_op(")")
                return Func(fname, args)
            return Col(tok.value)
        if tok.kind == "op" and tok.value == "(":
            node = self.comparison()
            self.expect_op(")")
            return node
        raise ExpressionError(f"Unexpected token {tok.value!r}.")

    def case_expr(self) -> Case:
        whens: list[tuple[object, object]] = []
        self.expect_keyword("WHEN")
        while True:
            cond = self.comparison()
            self.expect_keyword("THEN")
            result = self.comparison()
            whens.append((cond, result))
            tok = self.peek()
            if tok and tok.kind == "keyword" and tok.value == "WHEN":
                self.next()
                continue
            break
        else_ = None
        tok = self.peek()
        if tok and tok.kind == "keyword" and tok.value == "ELSE":
            self.next()
            else_ = self.comparison()
        self.expect_keyword("END")
        return Case(whens, else_)


def parse_expression(text: str) -> object:
    if not text or not text.strip():
        raise ExpressionError("Expression is empty.")
    return _Parser(_tokenize(text)).parse()


def referenced_columns(node: object) -> set[str]:
    out: set[str] = set()

    def walk(n: object) -> None:
        if isinstance(n, Col):
            out.add(n.name)
        elif isinstance(n, Unary):
            walk(n.operand)
        elif isinstance(n, BinOp):
            walk(n.left)
            walk(n.right)
        elif isinstance(n, Func):
            for a in n.args:
                walk(a)
        elif isinstance(n, Case):
            for cond, res in n.whens:
                walk(cond)
                walk(res)
            if n.else_ is not None:
                walk(n.else_)

    walk(node)
    return out


def validate_expression(text: str, metric_aggregations: dict[str, str]) -> None:
    """Save-time validation. metric_aggregations maps non-calculated metric
    column names to their aggregation function. Raises ExpressionError."""
    node = parse_expression(text)
    for name in sorted(referenced_columns(node)):
        if name not in metric_aggregations:
            raise ExpressionError(
                f"Identifier {name!r} does not resolve to a non-calculated metric "
                "column of this endpoint."
            )
        if not metric_aggregations[name]:
            raise ExpressionError(
                f"Metric column {name!r} has no aggregation configured and cannot "
                "be used in a calculated metric."
            )


_AGG_SQL = {
    "sum": "SUM({col})",
    "avg": "AVG({col})",
    "count": "COUNT({col})",
    "count_distinct": "COUNT(DISTINCT {col})",
    "min": "MIN({col})",
    "max": "MAX({col})",
}


def compile_expression(text: str, metric_aggregations: dict[str, str]) -> str:
    """Compile a validated expression to a BigQuery SQL fragment.

    Every column reference is wrapped in its configured aggregation; every
    division is emitted as SAFE_DIVIDE.
    """
    validate_expression(text, metric_aggregations)
    node = parse_expression(text)

    def emit(n: object) -> str:
        if isinstance(n, Num):
            return n.value
        if isinstance(n, Str):
            return n.value  # tokenizer guarantees internal quotes are doubled
        if isinstance(n, Col):
            template = _AGG_SQL[metric_aggregations[n.name]]
            return template.format(col=f"`{n.name}`")
        if isinstance(n, Unary):
            return f"(-{emit(n.operand)})"
        if isinstance(n, BinOp):
            if n.op == "/":
                return f"SAFE_DIVIDE({emit(n.left)}, {emit(n.right)})"
            return f"({emit(n.left)} {n.op} {emit(n.right)})"
        if isinstance(n, Func):
            return f"{n.name}({', '.join(emit(a) for a in n.args)})"
        if isinstance(n, Case):
            parts = ["CASE"]
            for cond, res in n.whens:
                parts.append(f"WHEN {emit(cond)} THEN {emit(res)}")
            if n.else_ is not None:
                parts.append(f"ELSE {emit(n.else_)}")
            parts.append("END")
            return " ".join(parts)
        raise ExpressionError(f"Unsupported node {type(n).__name__}.")

    return emit(node)
