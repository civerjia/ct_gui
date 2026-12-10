"""Least-squares straight line -- the one implementation.

Until 2026-12-10 the same sums were written out four times (the Richardson
fit, its plot, the MOSFET sweep's resistance fit and the pulse matcher's
drift line). Each caller still decides what a degenerate fit means for it
(refuse, or a slope of 0); this only does the arithmetic.
"""
from __future__ import annotations

from dataclasses import dataclass

__all__ = ["LineFit", "fit_line"]


@dataclass(frozen=True)
class LineFit:
    """y = intercept + slope * x through n points, with the sums behind it."""

    n: int
    """Points fitted."""
    mean_x: float
    """Mean of x."""
    mean_y: float
    """Mean of y."""
    sxx: float
    """Sum of (x - mean_x)^2; 0 when every x is the same (no slope)."""
    sxy: float
    """Sum of (x - mean_x)(y - mean_y)."""
    syy: float
    """Sum of (y - mean_y)^2; 0 when every y is the same (no r2)."""

    @property
    def slope(self) -> float:
        """dy/dx; 0.0 when sxx is 0 (every x the same)."""
        return self.sxy / self.sxx if self.sxx else 0.0

    @property
    def intercept(self) -> float:
        """y at x = 0."""
        return self.mean_y - self.slope * self.mean_x

    @property
    def r2(self) -> float:
        """Coefficient of determination; 0.0 when sxx or syy is 0."""
        return (self.sxy * self.sxy) / (self.sxx * self.syy) if self.sxx and self.syy else 0.0

    def at(self, x: float) -> float:
        """The line's y at x."""
        return self.intercept + self.slope * x


def fit_line(xs: list, ys: list) -> LineFit:
    """Least-squares line through the points (xs[i], ys[i]); at least one point."""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    return LineFit(
        n=n, mean_x=mx, mean_y=my,
        sxx=sum((x - mx) ** 2 for x in xs),
        sxy=sum((x - mx) * (y - my) for x, y in zip(xs, ys)),
        syy=sum((y - my) ** 2 for y in ys),
    )
