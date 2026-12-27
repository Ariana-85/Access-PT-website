"""Local summaries of recorded clinic activity. Dates refer to appointment dates."""
from collections import defaultdict
from datetime import date, timedelta


def _recorded(value):
    return value is not None and str(value).strip().casefold() not in ("", "none", "unknown", "not recorded")


def build_insights(appointments, patients, start, end):
    """Summarize an inclusive date range without returning patient details."""
    if end < start:
        raise ValueError("End date must be on or after start date.")

    def empty_counts():
        return {"Booked": 0, "Cancelled": 0}

    counts = empty_counts()
    previous = empty_counts()
    span = (end - start).days + 1
    previous_start = start - timedelta(days=span)
    weeks = defaultdict(empty_counts)
    therapists = defaultdict(lambda: {"booked": 0, "cancelled": 0, "booked_minutes": 0})
    invalid_dates = 0
    missing_durations = 0
    for row in appointments:
        try:
            day = date.fromisoformat(row["date"])
        except (TypeError, ValueError):
            invalid_dates += 1
            continue
        status = str(row["status"] or "").strip().casefold()
        status = {"booked": "Booked", "cancelled": "Cancelled", "canceled": "Cancelled"}.get(status)
        if status is None:
            continue
        if previous_start <= day < start:
            previous[status] += 1
        if not start <= day <= end:
            continue
        counts[status] += 1
        monday = day - timedelta(days=day.weekday())
        weeks[monday][status] += 1
        name = str(row["therapist"] or "").strip() or "Unassigned"
        item = therapists[name]
        item["booked" if status == "Booked" else "cancelled"] += 1
        if status == "Booked":
            try:
                minutes = int(row["duration"])
                if minutes <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                missing_durations += 1
            else:
                item["booked_minutes"] += minutes

    first_monday = start - timedelta(days=start.weekday())
    week = first_monday
    weekly = []
    while week <= end:
        weekly.append({"week": week.isoformat(), **weeks[week]})
        week += timedelta(days=7)

    fields = ("mobility", "transfer_assistance", "wheelchair", "communication_needs")
    coverage = {
        field: sum(_recorded(patient[field]) for patient in patients)
        for field in fields
    }
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "counts": counts,
        "previous": previous,
        "weekly": weekly,
        "therapists": [
            {"trainer": name, **values}
            for name, values in sorted(
                therapists.items(), key=lambda item: (-item[1]["booked"], item[0].casefold())
            )
        ],
        "patient_count": len(patients),
        "coverage": coverage,
        "invalid_dates": invalid_dates,
        "missing_durations": missing_durations,
    }


def cancellation_rate(counts):
    total = counts["Booked"] + counts["Cancelled"]
    return 100 * counts["Cancelled"] / total if total else None


def summarize_insights(data):
    counts = data["counts"]
    rate = cancellation_rate(counts)
    rate_text = f"{rate:.1f}%" if rate is not None else "not available"
    lines = [
        f"Appointment dates {data['start']} through {data['end']}:",
        f"- {counts['Booked']} booked and {counts['Cancelled']} cancelled.",
        f"- Cancellation rate: {rate_text} of booked plus cancelled records.",
    ]
    previous_rate = cancellation_rate(data["previous"])
    if rate is not None and previous_rate is not None:
        lines.append(
            f"- Previous equal-length period: {previous_rate:.1f}% "
            f"({rate - previous_rate:+.1f} percentage points)."
        )
    if data["therapists"]:
        highest = max(item["booked"] for item in data["therapists"])
        if highest:
            names = [item.get("trainer", item.get("therapist")) for item in data["therapists"] if item["booked"] == highest]
            lines.append(f"- Most booked appointments: {', '.join(names)} ({highest}).")
    if counts["Booked"] + counts["Cancelled"] < 10:
        lines.append("- This is a small sample, so trends may be unstable.")
    if data["missing_durations"]:
        lines.append(f"- {data['missing_durations']} booked records lack a valid duration.")
    if data["invalid_dates"]:
        lines.append(f"- {data['invalid_dates']} records have invalid dates and were excluded.")
    return "\n".join(lines)
