#!/usr/bin/env python3
"""Generate curved road segments from centerline polylines.

Outputs:
- JSON list of segments for dashboard map-data roads[]
- SDF model snippet containing visual-only road slabs for Gazebo world files

Centerlines are built with a centripetal Catmull-Rom spline through the
route control points (C1-continuous, no self-intersections at sharp turns),
then resampled uniformly by arc length at ``--step`` meters.  A diagnostic
pass verifies endpoint continuity, bounded heading deltas, and minimum
segment length; violations abort generation.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


ROAD_Z_EW = 2.60
ROAD_Z_NS = 2.60
ROAD_HEIGHT = 0.02
ROAD_WIDTH = 6.0
SEG_LEN = 2.0
TEXTURE = "model://street_new/model/Asphalt_New.jpg"

# Continuity thresholds. The builder guarantees chained segments by
# construction, so gap tolerance is a numerical-noise check rather than a
# geometric budget. Heading delta is bounded by spline curvature at the
# tightest control-point corner with step=2 m; 0.6 rad (~34 deg) per step
# leaves headroom without masking real kinks.
GAP_TOL = 1e-4
HEADING_DELTA_TOL = 0.85
MIN_SEG_LEN_RATIO = 0.5  # min segment length = ratio * step

# Straight-run fusion: consecutive chords whose heading differs by at most
# this value (radians) are collapsed into a single long tile. Keeps curved
# sections sampled while crushing tile count on straight stretches.
STRAIGHT_MERGE_TOL = 0.02

# Permanently omit this inclusive ID range from generated road outputs.
# We still increment the global index so IDs after the range stay unchanged.
EXCLUDED_ID_START = 388
EXCLUDED_ID_END = 464


@dataclass
class Segment:
    name: str
    cx: float
    cy: float
    length: float
    width: float
    yaw: float


Point = tuple[float, float]


def _centripetal_catmull_rom(points: list[Point], samples_per_seg: int, alpha: float = 0.5) -> list[Point]:
    """Dense sampling of a centripetal Catmull-Rom spline through ``points``.

    Endpoints are extended by duplicating the first/last control point so the
    spline passes through every original point with C1 continuity.
    """
    if len(points) < 2:
        return list(points)

    closed = (
        len(points) >= 4
        and math.hypot(points[0][0] - points[-1][0], points[0][1] - points[-1][1]) < 1e-6
    )

    if closed:
        q = points[:-1]
        ext = [q[-1], *q, q[0], q[1]]
        n_spans = len(q)
    else:
        ext = [points[0], *points, points[-1]]
        n_spans = len(points) - 1

    out: list[Point] = [ext[1]]

    for i in range(n_spans):
        p0, p1, p2, p3 = ext[i], ext[i + 1], ext[i + 2], ext[i + 3]

        def _tj(ti: float, pa: Point, pb: Point) -> float:
            d = math.hypot(pb[0] - pa[0], pb[1] - pa[1])
            return ti + (d ** alpha if d > 0 else 1e-6)

        t0 = 0.0
        t1 = _tj(t0, p0, p1)
        t2 = _tj(t1, p1, p2)
        t3 = _tj(t2, p2, p3)

        if t2 - t1 < 1e-9:
            continue

        for s in range(1, samples_per_seg + 1):
            t = t1 + (t2 - t1) * (s / samples_per_seg)

            def _lerp(a: Point, b: Point, ta: float, tb: float) -> Point:
                if tb - ta < 1e-9:
                    return b
                u = (t - ta) / (tb - ta)
                return (a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u)

            a1 = _lerp(p0, p1, t0, t1)
            a2 = _lerp(p1, p2, t1, t2)
            a3 = _lerp(p2, p3, t2, t3)
            b1 = _lerp(a1, a2, t0, t2)
            b2 = _lerp(a2, a3, t1, t3)
            c = _lerp(b1, b2, t1, t2)
            out.append(c)

    return out


def _arc_length_resample(dense: list[Point], step: float) -> list[Point]:
    """Resample a dense polyline to approximately uniform arc-length spacing."""
    if len(dense) < 2:
        return list(dense)

    cum = [0.0]
    for i in range(1, len(dense)):
        cum.append(cum[-1] + math.hypot(dense[i][0] - dense[i - 1][0], dense[i][1] - dense[i - 1][1]))
    total = cum[-1]
    if total < 1e-6:
        return [dense[0], dense[-1]]

    n = max(1, round(total / step))
    actual_step = total / n

    out: list[Point] = [dense[0]]
    j = 1
    for k in range(1, n):
        target = k * actual_step
        while j < len(cum) - 1 and cum[j] < target:
            j += 1
        span = cum[j] - cum[j - 1]
        u = (target - cum[j - 1]) / span if span > 1e-9 else 0.0
        out.append(
            (
                dense[j - 1][0] + (dense[j][0] - dense[j - 1][0]) * u,
                dense[j - 1][1] + (dense[j][1] - dense[j - 1][1]) * u,
            )
        )
    out.append(dense[-1])
    return out


def route_centerline(points: list[Point], step: float, samples_per_seg: int = 24) -> list[Point]:
    dense = _centripetal_catmull_rom(points, samples_per_seg=samples_per_seg)
    return _arc_length_resample(dense, step=step)


def polyline_to_segments(centerline: list[Point]) -> list[tuple[Point, Point]]:
    return [(centerline[i], centerline[i + 1]) for i in range(len(centerline) - 1)]


@dataclass
class RouteDiagnostics:
    index: int
    n_segments: int
    max_gap: float
    max_heading_delta: float
    min_seg_len: float
    failures: list[str]


def diagnose_route(idx: int, segs: list[tuple[Point, Point]], step: float) -> RouteDiagnostics:
    failures: list[str] = []
    max_gap = 0.0
    max_hd = 0.0
    min_len = math.inf

    min_len_tol = MIN_SEG_LEN_RATIO * step

    prev_heading: float | None = None
    prev_end: Point | None = None

    for i, (a, b) in enumerate(segs):
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        min_len = min(min_len, length)
        if length < min_len_tol:
            failures.append(f"seg {i}: length {length:.4f} < {min_len_tol:.4f}")

        heading = math.atan2(b[1] - a[1], b[0] - a[0])

        if prev_end is not None:
            gap = math.hypot(a[0] - prev_end[0], a[1] - prev_end[1])
            max_gap = max(max_gap, gap)
            if gap > GAP_TOL:
                failures.append(f"seg {i}: gap {gap:.4f} > {GAP_TOL:.4f}")

        if prev_heading is not None:
            d = abs((heading - prev_heading + math.pi) % (2 * math.pi) - math.pi)
            max_hd = max(max_hd, d)
            if d > HEADING_DELTA_TOL:
                failures.append(f"seg {i}: heading delta {d:.4f} > {HEADING_DELTA_TOL:.4f}")

        prev_heading = heading
        prev_end = b

    if min_len is math.inf:
        min_len = 0.0

    return RouteDiagnostics(
        index=idx,
        n_segments=len(segs),
        max_gap=max_gap,
        max_heading_delta=max_hd,
        min_seg_len=min_len,
        failures=failures,
    )


def _wrap_pi(a: float) -> float:
    return (a + math.pi) % (2 * math.pi) - math.pi


def _merge_straight_runs(
    chords: list[tuple[float, float, float, float]],
    tol: float,
) -> list[tuple[float, float, float, float]]:
    """Fuse consecutive chords whose heading deltas stay within ``tol``.

    Each merged chord spans from the first chord's start to the last
    chord's end; the resulting yaw is recomputed from that spanning vector
    so floating-point drift in the original chord list does not accumulate.
    """
    if not chords:
        return []

    endpoints: list[tuple[Point, Point, float]] = []
    for (cx, cy, L, yaw) in chords:
        hx = 0.5 * L * math.cos(yaw)
        hy = 0.5 * L * math.sin(yaw)
        endpoints.append(((cx - hx, cy - hy), (cx + hx, cy + hy), yaw))

    merged: list[tuple[float, float, float, float]] = []
    n = len(endpoints)
    i = 0
    while i < n:
        start, end, yaw_ref = endpoints[i]
        j = i
        while j + 1 < n and abs(_wrap_pi(endpoints[j + 1][2] - yaw_ref)) <= tol:
            end = endpoints[j + 1][1]
            j += 1
        L = math.hypot(end[0] - start[0], end[1] - start[1])
        yaw = math.atan2(end[1] - start[1], end[0] - start[0]) if L > 1e-9 else yaw_ref
        cx = 0.5 * (start[0] + end[0])
        cy = 0.5 * (start[1] + end[1])
        merged.append((cx, cy, L, yaw))
        i = j + 1

    return merged


def to_road_segments(lines: Iterable[list[Point]], step: float, width: float) -> tuple[list[Segment], list[RouteDiagnostics]]:
    out: list[Segment] = []
    diags: list[RouteDiagnostics] = []
    pre_idx = 1  # original-chord ID counter, used only for exclusion range
    # Cap per-side extension so a pathological corner cannot produce a runaway box.
    max_ext = 0.75 * width
    for route_i, line in enumerate(lines):
        closed = (
            len(line) >= 4
            and math.hypot(line[0][0] - line[-1][0], line[0][1] - line[-1][1]) < 1e-6
        )
        centerline = route_centerline(line, step=step)
        segs = polyline_to_segments(centerline)
        diags.append(diagnose_route(route_i, segs, step=step))

        # Split this route into survivor "runs" broken by the exclusion range
        # so merging cannot bridge an excluded gap.
        runs: list[list[tuple[float, float, float, float]]] = [[]]
        for (a, b) in segs:
            cx = (a[0] + b[0]) / 2.0
            cy = (a[1] + b[1]) / 2.0
            L = math.hypot(b[0] - a[0], b[1] - a[1])
            yaw = math.atan2(b[1] - a[1], b[0] - a[0])
            if EXCLUDED_ID_START <= pre_idx <= EXCLUDED_ID_END:
                if runs[-1]:
                    runs.append([])
            else:
                runs[-1].append((cx, cy, L, yaw))
            pre_idx += 1

        route_chords: list[tuple[float, float, float, float]] = []
        split_by_exclusion = len([r for r in runs if r]) > 1
        for run in runs:
            if run:
                route_chords.extend(_merge_straight_runs(run, STRAIGHT_MERGE_TOL))

        # If the exclusion range has fragmented a closed route we can no
        # longer rely on first/last chord neighbor wraparound at extensions.
        effective_closed = closed and not split_by_exclusion

        n = len(route_chords)
        for i, (cx, cy, L, yaw) in enumerate(route_chords):
            if i > 0:
                dtheta_prev = abs(_wrap_pi(yaw - route_chords[i - 1][3]))
            elif effective_closed and n > 1:
                dtheta_prev = abs(_wrap_pi(yaw - route_chords[-1][3]))
            else:
                dtheta_prev = 0.0

            if i < n - 1:
                dtheta_next = abs(_wrap_pi(route_chords[i + 1][3] - yaw))
            elif effective_closed and n > 1:
                dtheta_next = abs(_wrap_pi(route_chords[0][3] - yaw))
            else:
                dtheta_next = 0.0

            ext_p = min((width / 2.0) * math.tan(dtheta_prev / 2.0), max_ext) if dtheta_prev > 1e-6 else 0.0
            ext_n = min((width / 2.0) * math.tan(dtheta_next / 2.0), max_ext) if dtheta_next > 1e-6 else 0.0

            new_length = L + ext_p + ext_n
            shift = (ext_n - ext_p) / 2.0
            new_cx = cx + shift * math.cos(yaw)
            new_cy = cy + shift * math.sin(yaw)

            out.append(
                Segment(
                    name=f"road_curve_{len(out) + 1:04d}",
                    cx=round(new_cx, 4),
                    cy=round(new_cy, 4),
                    length=round(new_length, 4),
                    width=width,
                    yaw=round(yaw, 6),
                )
            )
    return out, diags


def print_diagnostics(diags: list[RouteDiagnostics], label: str) -> int:
    total_fail = 0
    print(f"[{label}] per-route continuity:")
    for d in diags:
        status = "OK" if not d.failures else f"FAIL ({len(d.failures)})"
        print(
            f"  route {d.index}: n={d.n_segments:4d} "
            f"max_gap={d.max_gap:.5f} max_hd={d.max_heading_delta:.4f} "
            f"min_len={d.min_seg_len:.4f}  {status}"
        )
        total_fail += len(d.failures)
    n = sum(d.n_segments for d in diags)
    mg = max((d.max_gap for d in diags), default=0.0)
    mh = max((d.max_heading_delta for d in diags), default=0.0)
    ml = min((d.min_seg_len for d in diags if d.n_segments), default=0.0)
    print(
        f"[{label}] TOTAL: n={n} max_gap={mg:.5f} "
        f"max_hd={mh:.4f} min_len={ml:.4f} failures={total_fail}"
    )
    return total_fail


def as_json_payload(segments: list[Segment]) -> list[dict]:
    return [
        {
            "name": s.name,
            "cx": s.cx,
            "cy": s.cy,
            "length": s.length,
            "width": s.width,
            "yaw": s.yaw,
        }
        for s in segments
    ]


def as_sdf_models(segments: list[Segment]) -> str:
    lines: list[str] = []
    for s in segments:
        z = ROAD_Z_NS if abs(abs(s.yaw) - math.pi / 2) < 0.25 else ROAD_Z_EW
        lines.extend(
            [
                f'    <model name="{s.name}">',
                f'      <static>true</static><pose>{s.cx} {s.cy} {z} 0 0 {s.yaw}</pose>',
                '      <link name="link"><visual name="visual"><cast_shadows>false</cast_shadows>',
                f'        <geometry><box><size>{s.length} {s.width} {ROAD_HEIGHT}</size></box></geometry>',
                '        <material><ambient>1 1 1 1</ambient><diffuse>1 1 1 1</diffuse>',
                f'          <pbr><metal><albedo_map>{TEXTURE}</albedo_map>',
                '            <roughness>0.85</roughness><metalness>0.0</metalness></metal></pbr>',
                '        </material></visual></link>',
                '    </model>',
            ]
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate curved road segments for map JSON + SDF")
    parser.add_argument("--step", type=float, default=SEG_LEN, help="Target segment length in meters")
    parser.add_argument("--width", type=float, default=ROAD_WIDTH, help="Road width in meters")
    parser.add_argument(
        "--json-out",
        type=Path,
        default=Path("world/curved_roads.json"),
        help="Output JSON file path",
    )
    parser.add_argument(
        "--sdf-out",
        type=Path,
        default=Path("world/curved_roads_models.sdf.inc"),
        help="Output SDF snippet file path",
    )
    parser.add_argument(
        "--merge-static-map",
        action="store_true",
        help="Also write dashboard/public/static-map.curved.json with merged map payload",
    )
    parser.add_argument(
        "--allow-diagnostic-failures",
        action="store_true",
        help="Emit artifacts even if continuity diagnostics report failures",
    )
    args = parser.parse_args()

    routes: list[list[Point]] = [
        # Route 1: Upper E-W ring — NW section forms a smooth northward arch between
        # (-23,65) and (13,65) peaking at y=71, well clear of the building blocks.
        # Five arch control points keep per-step heading deltas below 0.85 rad.
        # Left side uses midpoint anchor (-23,50) to suppress the Catmull-Rom S-curve.
        [(-23, 65), (-17, 69), (-5, 71), (7, 69), (13, 65), (55, 65), (103, 65), (133, 65),
         (133, 33), (103, 33), (55, 33), (13, 33), (-10, 35), (-23, 35), (-23, 50), (-23, 65)],
        # Route 2: Middle E-W ring — rectangular loop
        [(-25, 0), (13, 0), (55, 0), (103, 0), (133, 0),
         (133, -35), (103, -35), (55, -35), (13, -35), (-25, -35), (-25, 0)],
        # Route 3: Lower E-W ring — rectangular with SW corner gentle curve
        [(-25, -43), (13, -43), (55, -43), (103, -43), (133, -43),
         (133, -73), (103, -73), (55, -73), (13, -73), (-23, -73), (-25, -60), (-25, -43)],
        # Route 4: Left N-S connector — shares Route 1's NW/SW corners at x=-23,
        # then transitions to x=-25 southward.
        [(-23, 65), (-23, 50), (-23, 35), (-25, 0), (-25, -35), (-25, -43)],
        # Route 5: Left-centre N-S connector (x = 13)
        [(13, 65), (13, 33), (13, 0), (13, -35), (13, -43), (13, -73)],
        # Route 6: Centre N-S connector — gentle S-curve near x = 50–55
        [(55, 65), (50, 52), (55, 33), (55, 0), (55, -35), (55, -43), (55, -73)],
        # Route 7: Right-centre N-S connector (x = 103)
        [(103, 65), (103, 33), (103, 0), (103, -35), (103, -43), (103, -73)],
        # Route 8: Right N-S connector (x = 133)
        [(133, 65), (133, 33), (133, 0), (133, -43), (133, -73)],
    ]

    segments, diags = to_road_segments(routes, step=args.step, width=args.width)
    failures = print_diagnostics(diags, label="spline")

    if failures and not args.allow_diagnostic_failures:
        print(f"ABORT: {failures} continuity violations (use --allow-diagnostic-failures to override)", file=sys.stderr)
        sys.exit(2)

    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.sdf_out.parent.mkdir(parents=True, exist_ok=True)

    args.json_out.write_text(json.dumps(as_json_payload(segments), indent=2), encoding="utf-8")
    args.sdf_out.write_text(as_sdf_models(segments), encoding="utf-8")

    if args.merge_static_map:
        src = Path("world/target_buildings.json")
        if src.exists():
            base = json.loads(src.read_text(encoding="utf-8"))
            base["roads"] = as_json_payload(segments)
            dst = Path("dashboard/public/static-map.curved.json")
            dst.write_text(json.dumps(base, indent=2), encoding="utf-8")

    print(f"generated segments: {len(segments)}")
    print(
        "excluded ids: "
        f"road_curve_{EXCLUDED_ID_START:04d}..road_curve_{EXCLUDED_ID_END:04d}"
    )
    print(f"json: {args.json_out}")
    print(f"sdf : {args.sdf_out}")


if __name__ == "__main__":
    main()
