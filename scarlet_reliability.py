"""Read-only behavioral checks for Scarlett's local routing and review logic."""
from types import SimpleNamespace

from Scarlet import ScarletBrain, rank_saved_notes
from scarlet_agents import AgentCoordinator, AgentResult
import access_auth


def run_reliability_checks():
    """Run small deterministic checks without calling Ollama or changing clinic data."""
    checks = {}

    try:
        required = {
            "Memory", "Navigation", "Knowledge retrieval", "Scheduling",
            "Documents and images", "Conversation", "Clinic records", "Reviewer",
        }
        actual = set(AgentCoordinator().agent_names)
        checks["Specialist agent roster"] = (
            required.issubset(actual),
            "All expected agents are registered." if required.issubset(actual)
            else "Missing agents: " + ", ".join(sorted(required - actual)),
        )
    except Exception as exc:
        checks["Specialist agent roster"] = (False, type(exc).__name__)

    try:
        from scarlet_agents import NavigationAgent
        result = NavigationAgent().handle("Could you take me to the calendar?", None, {})
        passed = bool(result and result.answer[1] == "Appointments")
        checks["Natural-language navigation"] = (
            passed, "Calendar directions resolve to Appointments." if passed
            else "Calendar direction did not resolve to Appointments.",
        )
    except Exception as exc:
        checks["Natural-language navigation"] = (False, type(exc).__name__)

    try:
        steps = ScarletBrain.task_steps("show dashboard and then open appointments")
        passed = len(steps) == 2
        checks["Multi-step request planning"] = (
            passed, "Two explicit steps were separated." if passed
            else "The sample two-step request was not separated.",
        )
    except Exception as exc:
        checks["Multi-step request planning"] = (False, type(exc).__name__)

    try:
        notes = [
            (1, "preference", "The user prefers voice dictation for accessibility."),
            (2, "workflow", "Therapist matching checks appointment duration."),
        ]
        ranked = rank_saved_notes("What did I tell you about voice controls?", notes)
        passed = bool(ranked and ranked[0][1] == 1)
        checks["Natural-language knowledge ranking"] = (
            passed, "Relevant saved note ranks first." if passed
            else "The relevant sample note did not rank first.",
        )
    except Exception as exc:
        checks["Natural-language knowledge ranking"] = (False, type(exc).__name__)

    try:
        reviewer = AgentCoordinator().reviewer
        brain = SimpleNamespace(action_context=None)
        tools = {"verify_action": lambda reply: True}
        valid = AgentResult("Scheduling", ("Booked appointment #42.", "Appointments"), "action")
        malformed = AgentResult("Scheduling", ("Maybe booked.", "Appointments"), "action")
        valid_status = reviewer.review("book an appointment", valid, brain, tools)
        malformed_status = reviewer.review("book an appointment", malformed, brain, tools)
        passed = valid_status == "done" and malformed_status == "blocked"
        checks["Action-result review"] = (
            passed, "Reviewer accepts a verified format and rejects a malformed result."
            if passed else "Reviewer behavior did not match the expected outcomes.",
        )
    except Exception as exc:
        checks["Action-result review"] = (False, type(exc).__name__)

    try:
        sample = "reliability-check-password"
        encoded = access_auth.hash_password(sample)
        passed = (
            encoded.startswith("pbkdf2_sha256$")
            and access_auth.verify_password(sample, encoded)
            and not access_auth.verify_password(sample + "-wrong", encoded)
        )
        checks["Password hashing"] = (
            passed, "PBKDF2 accepts the sample password and rejects a wrong one."
            if passed else "Password verification returned an unexpected result.",
        )
    except Exception as exc:
        checks["Password hashing"] = (False, type(exc).__name__)

    try:
        passed = set(access_auth.ROLES) == {"patient", "therapist", "administrator"}
        checks["Role definitions"] = (
            passed, "Patient, therapist, and administrator roles are defined."
            if passed else "The configured account roles are incomplete.",
        )
    except Exception as exc:
        checks["Role definitions"] = (False, type(exc).__name__)

    return checks
