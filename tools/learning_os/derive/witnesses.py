"""Finite exact checks for mathematical implications. No expression interpreter."""
from __future__ import annotations

from fractions import Fraction
from itertools import product

TOPICS = ("quantifiers", "converse", "transpose", "covariance", "pooling", "jensen", "convex")


def _matrix_product(a: tuple[int, ...], b: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(a[2*i] * b[j] + a[2*i+1] * b[j+2] for i in range(2) for j in range(2))


def _transpose(m: tuple[int, ...]) -> tuple[int, ...]:
    return m[0], m[2], m[1], m[3]


def witness(topic: str) -> str | None:
    """Supply the premise, search domain and enough data to reproduce a failure."""
    if topic == "witness":
        return "Finite checks only. Inspect witness-" + ", witness-".join(TOPICS) + "."
    if topic not in {"witness-" + name for name in TOPICS}:
        return None
    name = topic.removeprefix("witness-")
    count = 0
    if name in {"quantifiers", "converse"}:
        claim = "∀x∃y R ⇒ ∃y∀x R" if name == "quantifiers" else "∃y∀x R ⇒ ∀x∃y R"
        scope = "all binary relations on nonempty X=Y={0,…,n−1}, n=1…3"
        for n in range(1, 4):
            for bits in product((0, 1), repeat=n*n):
                count += 1
                rows = [bits[i:i+n] for i in range(0, len(bits), n)]
                varies = all(any(row) for row in rows)
                fixed = any(all(col) for col in zip(*rows, strict=True))
                if (varies and not fixed) if name == "quantifiers" else (fixed and not varies):
                    return f"Counterexample to {claim} within {scope}. Rows of R = {rows}."
    elif name == "transpose":
        claim = "(AB)ᵀ = AᵀBᵀ"
        scope = "row-major 2×2 matrices with entries 0, 1"
        for a, b in product(product((0, 1), repeat=4), repeat=2):
            count += 1
            lhs = _transpose(_matrix_product(a, b))
            rhs = _matrix_product(_transpose(a), _transpose(b))
            if lhs != rhs:
                return f"Counterexample to {claim} within {scope}. A={a}, B={b}. {lhs} ≠ {rhs}."
    elif name == "pooling":
        claim = "larger rates in both groups imply a larger pooled rate"
        scope = "two groups per method, 1–5 observations per group"
        rates = [(Fraction(x, n), x, n) for n in range(1, 6) for x in range(n+1)]
        for r1, r2, s1, s2 in product(rates, repeat=4):
            if r1[0] <= s1[0] or r2[0] <= s2[0]:
                continue
            count += 1
            first = Fraction(r1[1]+r2[1], r1[2]+r2[2])
            second = Fraction(s1[1]+s2[1], s1[2]+s2[2])
            if first < second:
                return (f"Counterexample to {claim} within {scope}. Successes/trials "
                        f"{r1[1]}/{r1[2]} > {s1[1]}/{s1[2]}, {r2[1]}/{r2[2]} > {s2[1]}/{s2[2]}. "
                        f"Pooled {first} < {second}. The weights differ.")
    elif name == "covariance":
        claim = "zero covariance implies independence"
        scope = "X uniform on {-1,0,1}, Y=f(X) binary"
        for values in product((0, 1), repeat=3):
            count += 1
            covariance = Fraction(values[2]-values[0], 3)
            joint = Fraction(values[1], 3)
            independent = Fraction(sum(values), 9)
            if covariance == 0 and joint != independent:
                return (f"Counterexample to {claim} within {scope}. f={values} in order. "
                        f"Cov=0, P(X=0,Y=1)={joint} ≠ P(X=0)P(Y=1)={independent}.")
    else:
        claim = "f(E[X]) ≤ E[f(X)]"
        scope = "two equiprobable integers in [−3,3] and f(x)=" + ("x²" if name == "convex" else "−x²")
        sign = 1 if name == "convex" else -1
        for x, y in product(range(-3, 4), repeat=2):
            count += 1
            left = sign * Fraction(x+y, 2)**2
            right = sign * Fraction(x*x+y*y, 2)
            if left > right:
                return (f"Counterexample to {claim} without convexity within {scope}. "
                        f"X takes {x}, {y}. {left} > {right}.")
    return f"No counterexample to {claim} in {count} checks over {scope}. This is not a proof."
