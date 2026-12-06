"""Expressions: from the parsed form to a small tree kept as JSON, and its evaluation.

The tree is nested lists, so it can sit in a column of the store:

    ["num", 6.5]  ["str", "a"]  ["bool", true]  ["code", "A01"]
    ["name", "Farm.herd"]             before name resolution
    ["var", 12]  ["local", 2]  ["param", "soy_share"]   after it
    ["neg", e]  ["not", e]  ["bin", "+", a, b]  ["cmp", "<", a, b]
    ["and", [e, ...]]  ["or", [e, ...]]
    ["call", "min", [e, ...], {"name": e}]
    ["cond", [[condition or null, value], ...]]
    ["draw", 3]                       how far a value with a spread is from the one written,
                                      in the measure of its spread; 0 unless a sample is drawn

Evaluation takes a function that gives the value of a leaf. The values may
be numbers, numpy arrays (one element per member of a population), or
Affine objects. With Affine leaves, an expression that is linear in the
interfaces comes out as a row of coefficients; one that is not raises
NotAffine and the solver evaluates it by value instead.
"""
import json

import numpy as np

LEAVES = ("name", "var", "local", "param")


def convert(node):
    """A textX expression object to the tree form."""
    k = type(node).__name__
    if k == "OrExpr":
        parts = [convert(o) for o in node.operands]
        return parts[0] if len(parts) == 1 else ["or", parts]
    if k == "AndExpr":
        parts = [convert(o) for o in node.operands]
        return parts[0] if len(parts) == 1 else ["and", parts]
    if k == "NotExpr":
        inner = convert(node.operand)
        return ["not", inner] if node.negated else inner
    if k == "Comparison":
        left = convert(node.left)
        return ["cmp", node.op, left, convert(node.right)] if node.op else left
    if k in ("Sum", "Product"):
        tree = convert(node.operands[0])
        for op, operand in zip(node.ops, node.operands[1:]):
            tree = ["bin", op, tree, convert(operand)]
        return tree
    if k == "Unary":
        inner = convert(node.operand)
        return ["neg", inner] if node.sign == "-" else inner
    if k == "Power":
        base = convert(node.base)
        return ["bin", "**", base, convert(node.exponent)] if node.exponent is not None else base
    if k == "Parenthesized":
        return convert(node.inner)
    if k == "FunctionCall":
        args = [convert(a.value) for a in node.arguments if not a.name]
        named = {a.name: convert(a.value) for a in node.arguments if a.name}
        return ["call", node.function, args, named]
    if k == "Conditions":
        return ["cond", [[convert(c.condition) if c.condition is not None else None,
                          convert(c.value)] for c in node.cases]]
    if k == "NumberLiteral":
        return ["num", float(node.value)]
    if k == "StringLiteral":
        return ["str", node.value]
    if k == "BooleanLiteral":
        return ["bool", str(node.value).lower() == "true"]
    if k == "CodeReference":
        return ["code", node.code]
    if k == "NameReference":
        return ["name", node.name]
    raise TypeError(f"Not an expression node: {k}")


def resolve(tree, resolver):
    """Replace every ["name", x] by what resolver(x) returns (a leaf)."""
    k = tree[0]
    if k == "name":
        return resolver(tree[1])
    if k in ("neg", "not"):
        return [k, resolve(tree[1], resolver)]
    if k in ("bin", "cmp"):
        return [k, tree[1], resolve(tree[2], resolver), resolve(tree[3], resolver)]
    if k in ("and", "or"):
        return [k, [resolve(t, resolver) for t in tree[1]]]
    if k == "call":
        return [k, tree[1], [resolve(t, resolver) for t in tree[2]],
                {n: resolve(t, resolver) for n, t in tree[3].items()}]
    if k == "cond":
        return [k, [[resolve(c, resolver) if c is not None else None, resolve(v, resolver)]
                    for c, v in tree[1]]]
    return tree


def leaves(tree, found=None):
    """All leaves of the kinds in LEAVES, as (kind, value) pairs."""
    found = [] if found is None else found
    k = tree[0]
    if k in LEAVES:
        found.append((k, tree[1]))
    elif k in ("neg", "not"):
        leaves(tree[1], found)
    elif k in ("bin", "cmp"):
        leaves(tree[2], found)
        leaves(tree[3], found)
    elif k in ("and", "or"):
        for t in tree[1]:
            leaves(t, found)
    elif k == "call":
        for t in list(tree[2]) + list(tree[3].values()):
            leaves(t, found)
    elif k == "cond":
        for c, v in tree[1]:
            if c is not None:
                leaves(c, found)
            leaves(v, found)
    return found


def drawn(tree, draws):
    """The tree with every ["draw", i] made the number draws[i]: one sample of the model."""
    k = tree[0]
    if k == "draw":
        return ["num", float(draws[tree[1]])]
    return _mapped(tree, lambda t: drawn(t, draws))


def _mapped(tree, f):
    k = tree[0]
    if k in ("neg", "not"):
        return [k, f(tree[1])]
    if k in ("bin", "cmp"):
        return [k, tree[1], f(tree[2]), f(tree[3])]
    if k in ("and", "or"):
        return [k, [f(t) for t in tree[1]]]
    if k == "call":
        return [k, tree[1], [f(t) for t in tree[2]], {n: f(t) for n, t in tree[3].items()}]
    if k == "cond":
        return [k, [[f(c) if c is not None else None, f(v)] for c, v in tree[1]]]
    return tree


def spread(tree, amount, relative, index):
    """A value with its spread: value * (1 + amount * draw), or value + amount * draw."""
    step = ["bin", "*", amount, ["draw", index]]
    return ["bin", "*", tree, ["bin", "+", ["num", 1.0], step]] if relative else ["bin", "+", tree, step]


class NotAffine(Exception):
    """The expression is not linear in the interfaces it names."""


class Affine:
    """constant + sum of coefficient * variable. Coefficients may be arrays."""

    __array_priority__ = 1000  # numpy leaves the arithmetic to this class

    def __init__(self, terms=None, const=0.0):
        self.terms = terms or {}
        self.const = const

    @staticmethod
    def of(value):
        return value if isinstance(value, Affine) else Affine(const=value)

    def __add__(self, other):
        other = Affine.of(other)
        terms = dict(self.terms)
        for ref, coef in other.terms.items():
            terms[ref] = terms[ref] + coef if ref in terms else coef
        return Affine(terms, self.const + other.const)

    __radd__ = __add__

    def __neg__(self):
        return Affine({r: -c for r, c in self.terms.items()}, -self.const)

    def __sub__(self, other):
        return self + (-Affine.of(other))

    def __rsub__(self, other):
        return Affine.of(other) + (-self)

    def __mul__(self, other):
        if isinstance(other, Affine):
            if other.terms and self.terms:
                raise NotAffine("product of two interfaces")
            if other.terms:
                return other * self.const
            other = other.const
        return Affine({r: c * other for r, c in self.terms.items()}, self.const * other)

    __rmul__ = __mul__

    def __truediv__(self, other):
        if isinstance(other, Affine):
            if other.terms:
                raise NotAffine("division by an interface")
            other = other.const
        return Affine({r: c / other for r, c in self.terms.items()}, self.const / other)

    def _no(self, *_):
        raise NotAffine("not linear")

    __rtruediv__ = __pow__ = __rpow__ = __mod__ = __rmod__ = _no
    __lt__ = __le__ = __gt__ = __ge__ = __eq__ = __ne__ = _no
    __hash__ = None


def _plain(value):
    if isinstance(value, Affine):
        if value.terms:
            raise NotAffine("function or condition of an interface")
        return value.const
    return value


FUNCTIONS = {
    "abs": np.abs, "sqrt": np.sqrt, "exp": np.exp, "log": np.log,
    "floor": np.floor, "ceil": np.ceil, "round": np.round,
    "min": lambda *a: np.minimum.reduce(a), "max": lambda *a: np.maximum.reduce(a),
    "floordiv": np.floor_divide,
}

_BIN = {
    "+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b,
    "/": lambda a, b: a / b, "%": lambda a, b: a % b,
    "**": lambda a, b: a ** b, "^": lambda a, b: a ** b,
}
_CMP = {
    "<": np.less, "<=": np.less_equal, ">": np.greater, ">=": np.greater_equal,
    "==": np.equal, "!=": np.not_equal, "<>": np.not_equal,
}


def evaluate(tree, leaf):
    """Value of a tree. leaf(kind, value) gives the value of a var, local or param."""
    k = tree[0]
    if k in ("num", "bool", "str", "code"):
        return tree[1]
    if k in LEAVES:
        return leaf(k, tree[1])
    if k == "draw":
        return 0.0
    if k == "neg":
        return -evaluate(tree[1], leaf)
    if k == "not":
        return np.logical_not(_plain(evaluate(tree[1], leaf)))
    if k == "bin":
        return _BIN[tree[1]](evaluate(tree[2], leaf), evaluate(tree[3], leaf))
    if k == "cmp":
        return _CMP[tree[1]](_plain(evaluate(tree[2], leaf)), _plain(evaluate(tree[3], leaf)))
    if k in ("and", "or"):
        op = np.logical_and if k == "and" else np.logical_or
        value = _plain(evaluate(tree[1][0], leaf))
        for t in tree[1][1:]:
            value = op(value, _plain(evaluate(t, leaf)))
        return value
    if k == "call":
        if tree[1] not in FUNCTIONS:
            raise ValueError(f"Unknown function '{tree[1]}'")
        if tree[3]:
            raise ValueError(f"Function '{tree[1]}' takes no named arguments")
        return FUNCTIONS[tree[1]](*[_plain(evaluate(t, leaf)) for t in tree[2]])
    if k == "cond":
        return _conditions(tree[1], leaf)
    raise ValueError(f"Unknown expression node '{k}'")


def _conditions(cases, leaf):
    if not cases:
        return np.nan
    condition, value = cases[0]
    if condition is None:
        return evaluate(value, leaf)
    test = _plain(evaluate(condition, leaf))
    if np.ndim(test) == 0:
        return evaluate(value, leaf) if bool(test) else _conditions(cases[1:], leaf)
    return np.where(test, _plain(evaluate(value, leaf)), _plain(_conditions(cases[1:], leaf)))


def parameter_values(parameters, overrides, draws=None):
    """Parameters to numbers, each after the ones it depends on. "draws": one sample."""
    trees = {p["name"]: json.loads(p["expr"]) if p["expr"] else None for p in parameters}
    trees.update({name: json.loads(expr) for name, expr in overrides.items()})
    if draws is not None:
        trees = {name: drawn(tree, draws) if tree is not None else None for name, tree in trees.items()}
    values, pending = {}, dict(trees)
    while pending:
        progressed = False
        for name, tree in list(pending.items()):
            if tree is None:
                values[name] = np.nan
            else:
                needed = [v for k, v in leaves(tree) if k == "param"]
                if any(n in pending and n != name for n in needed) or name in needed:
                    continue
                values[name] = evaluate(tree, lambda k, v: values[v])
            del pending[name]
            progressed = True
        if not progressed:
            raise ValueError(f"Parameters defined in a loop: {', '.join(sorted(pending))}")
    return values
