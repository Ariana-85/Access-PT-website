"""Rank trainers using staff-recorded preferences. No clinical inference."""
import json
from scheduling_rules import is_valid_session_duration

SPECIALTIES = ("Physical Therapy",)
ACCOMMODATIONS = (
    "Step-free access", "Transfer assistance", "Written instructions",
    "Interpreter coordination", "Accessible equipment",
)


def read_accommodations(value):
    """None means not reviewed. An empty list means reviewed with none selected."""
    if value is None or value == "":
        return None
    try:
        items = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return None
    if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
        return None
    return list(dict.fromkeys(items))


def encode_accommodations(items):
    return json.dumps([item for item in ACCOMMODATIONS if item in items])


def can_fit(therapist, duration):
    try:
        return is_valid_session_duration(duration) and int(therapist["appointment_duration"]) >= int(duration)
    except (TypeError, ValueError, KeyError):
        return False


def match_details(patient, therapist):
    """Explain a preference match without asserting clinical suitability."""
    requested = (patient["requested_specialty"] or "").strip() if patient else ""
    specialty = (therapist["specialty"] or "").strip()
    needs = (read_accommodations(patient["requested_accommodations"]) or []) if patient else []
    supported = read_accommodations(therapist["supported_accommodations"])
    reasons, review = [], []
    if requested:
        if specialty and specialty.casefold() == requested.casefold():
            specialty_rank = 2
            reasons.append("requested specialty matches")
        elif not specialty:
            specialty_rank = 1
            review.append("specialty is not recorded")
        else:
            specialty_rank = 0
            review.append("specialty differs from the requested specialty")
    else:
        specialty_rank = 1
    supported_set = {item.casefold() for item in (supported or [])}
    confirmed = [item for item in needs if item.casefold() in supported_set]
    missing = [item for item in needs if item.casefold() not in supported_set]
    if confirmed:
        reasons.append("recorded support for " + ", ".join(confirmed))
    if missing:
        if supported is None:
            review.append("accommodations not reviewed: " + ", ".join(missing))
        else:
            review.append("support not recorded for " + ", ".join(missing))
    return {
        "priority": (specialty_rank, len(confirmed), -len(missing)),
        "reasons": reasons,
        "review": review,
    }


def rank_therapists(patient, therapists):
    """Preserve input order for ties."""
    return sorted(therapists, key=lambda t: match_details(patient, t)["priority"], reverse=True)


def match_description(patient, therapist):
    details = match_details(patient, therapist)
    parts = details["reasons"] + ["Review: " + item for item in details["review"]]
    return "; ".join(parts) if parts else "No matching preferences recorded"
