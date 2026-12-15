# backend/processing/report.py
"""
Turns one segment's LLM feedback into a trip-level report for the coach view.

The model is trained on 30-second segments, so its raw text talks about
"this segment" / "30 seconds". This module:
  1. scrubs that segment language so the text reads as a whole-trip review;
  2. wraps it in a structure built deterministically from the sensor
     features, with a different layout per severity, so LOW / MEDIUM / HIGH
     reports look clearly different even when the model's wording overlaps.

Nothing here calls the LLM, so changing templates needs no regeneration.
"""

import re

# Same thresholds as severity.assign_severity, with display text.
# (feature key, threshold, label, unit, coaching tip, weight)
# weight mirrors the severity score points: bumps count less than braking etc.
_CHECKS = [
    ("harsh_brake_count", 3, "Harsh braking", "events",
     "Leave a bigger following gap so stops can start earlier and more gently.", 2),
    ("harsh_accel_count", 3, "Harsh acceleration", "events",
     "Ease onto the throttle when pulling away; it saves fuel and tyres too.", 2),
    ("sharp_corner_count", 3, "Sharp cornering", "events",
     "Slow down before the bend, not in it, and steer with smooth inputs.", 2),
    ("bump_count", 3, "Bumps / rough road", "events",
     "Scan further ahead for potholes and slow down over rough surfaces.", 1),
    ("mean_abs_jerk", 2.5, "Jerky driving", "m/s³",
     "Smoother pedal transitions will make the ride steadier for passengers and cargo.", 2),
    ("avg_speed_kmh", 60, "High average speed", "km/h",
     "Keep to posted limits and adjust speed to traffic and road conditions.", 2),
]

_HEADERS = {
    "HIGH": "### 🔴 High-risk trip: action required",
    "MEDIUM": "### 🟡 Moderate-risk trip: room for improvement",
    "LOW": "### 🟢 Low-risk trip: good driving",
}

_NEXT_STEPS = {
    "HIGH": [
        "Schedule a one-to-one review with the driver about this trip.",
        "Watch the driver's next trips for the same pattern before clearing the alert.",
    ],
    "MEDIUM": [
        "Share this feedback with the driver; no formal review needed.",
        "Check again if the same issues show up on upcoming trips.",
    ],
    "LOW": [
        "No action needed. Consider recognising the driver for safe driving.",
    ],
}


def scrub_segment_language(text: str) -> str:
    """Rewrite references to 30-second segments/windows as references to the trip."""
    t = text
    # "this 30-second segment", "the 30s window", "thirty second period"
    t = re.sub(r"\b(?:30|thirty)[- ]?(?:s|sec|secs|second|seconds)?[- ]+"
               r"(?:segment|window|period|interval|stretch|sample|trip)s?\b",
               "trip", t, flags=re.IGNORECASE)
    # "in just 30 seconds", "within 30 seconds", "over 30 seconds"
    t = re.sub(r"\b(?:in|within|over|during)\s+(?:just\s+|only\s+)?(?:30|thirty)\s+seconds?\b",
               "on this trip", t, flags=re.IGNORECASE)
    # remaining standalone segment/window words
    t = re.sub(r"\b(segment|window)(s?)\b",
               lambda m: ("Trip" if m.group(1)[0].isupper() else "trip") + m.group(2),
               t, flags=re.IGNORECASE)
    t = re.sub(r"\b(trip)\s+\1\b", r"\1", t, flags=re.IGNORECASE)
    # sentence-start capitalisation for "on this trip" substitutions
    t = re.sub(r"(^|[.!?]\s+)on this trip", lambda m: m.group(1) + "On this trip", t)
    return t.strip()


def _flagged_issues(row: dict):
    """Metrics over their threshold: safety-critical first, then worst relative to its limit."""
    issues = []
    for key, limit, label, unit, tip, weight in _CHECKS:
        value = row.get(key, 0) or 0
        if value > limit:
            issues.append(((weight, value / limit), key, value, limit, label, unit, tip))
    issues.sort(key=lambda i: i[0], reverse=True)
    return issues


def _fmt(value):
    return f"{value:.1f}" if isinstance(value, float) and not float(value).is_integer() else f"{int(value)}"


def _count(n, word):
    n = int(n or 0)
    return f"{n} {word}" + ("" if n == 1 else "s")


def _at_a_glance(row: dict) -> str:
    parts = [
        f"avg {row.get('avg_speed_kmh', 0):.0f} km/h (max {row.get('max_speed_kmh', 0):.0f})",
        _count(row.get("harsh_brake_count"), "harsh brake"),
        _count(row.get("harsh_accel_count"), "harsh acceleration"),
        _count(row.get("sharp_corner_count"), "sharp corner"),
        _count(row.get("bump_count"), "bump"),
    ]
    return "**Trip at a glance:** " + " · ".join(parts)


def compose_coach_report(row: dict, severity: str, llm_text: str) -> str:
    """Markdown report for the Fleet Manager dashboard."""
    severity = severity if severity in _HEADERS else "LOW"
    issues = _flagged_issues(row)
    out = [_HEADERS[severity], "", _at_a_glance(row), ""]

    if severity == "HIGH":
        out.append("**Priority issues**")
        for n, (_, _, value, limit, label, unit, tip) in enumerate(issues[:3], 1):
            out.append(f"{n}. **{label}**: {_fmt(value)} {unit} (limit {_fmt(limit)}). {tip}")
        if not issues:
            out.append("1. Multiple metrics are near their limits; see the assessment below.")
        out.append("")

    out += ["**Coach's assessment**", "", scrub_segment_language(llm_text), ""]

    if severity == "MEDIUM":
        out.append("**Areas to improve**")
        for _, _, value, limit, label, unit, tip in issues[:2]:
            out.append(f"- **{label}** ({_fmt(value)} {unit}): {tip}")
        if not issues:
            out.append("- Keep inputs smooth; no single metric was over its limit.")
        out.append("")

    out.append("**Next steps**")
    out += [f"- {step}" for step in _NEXT_STEPS[severity]]
    return "\n".join(out)
