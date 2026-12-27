"""Local specialist agents coordinated over Scarlet's existing AccessPT tools."""
from dataclasses import dataclass
import re


@dataclass
class AgentResult:
    agent: str
    answer: object
    outcome: str


class SpecialistAgent:
    name = "Specialist"
    role = ""

    def handle(self, message, brain, tools):
        return None


class MemoryAgent(SpecialistAgent):
    name = "Memory"
    role = "Retrieve and save explicit conversational notes."
    def handle(self, message, brain, tools):
        answer = brain.note_command(message)
        return AgentResult(self.name, (answer, None), "done") if answer is not None else None


class NavigationAgent(SpecialistAgent):
    name = "Navigation"
    role = "Map conversational directions to AccessPT pages."
    destinations = (
        ("Dashboard", ("dashboard", "home", "home page", "overview")),
        ("Patient Profiles", ("patient profiles", "patient profile", "patients", "clients", "patient records")),
        ("Trainers", ("trainers", "trainer", "therapists", "therapist", "staff", "providers", "care team")),
        ("Appointments", ("appointments", "appointment", "calendar", "booking calendar", "schedule")),
        ("Gym Insights", ("gym insights", "clinic insights", "insights", "analytics", "reports", "gym reports")),
        ("Scarlet AI", ("scarlet ai", "scarlet", "assistant", "chat")),
    )

    def handle(self, message, brain, tools):
        text = message.strip().casefold()
        if not re.search(
            r"\b(?:open|go|navigate|take me|switch|bring up|show me|head)\b", text
        ):
            return None
        for page, aliases in self.destinations:
            if any(re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", text) for alias in aliases):
                return AgentResult(self.name, (f"Opening {page}.", page), "done")
        return None


class KnowledgeRetrievalAgent(SpecialistAgent):
    name = "Knowledge retrieval"
    role = "Find relevant saved knowledge from natural-language questions."

    def handle(self, message, brain, tools):
        answer = brain.retrieve_saved_knowledge(message)
        return AgentResult(self.name, (answer, None), "done") if answer is not None else None


class SchedulingAgent(SpecialistAgent):
    name = "Scheduling"
    role = "Use the existing booking, cancellation, availability, and conflict tools."
    def handle(self, message, brain, tools):
        for tool_name in ("scheduling_help", "action_dialogue", "explicit_action"):
            answer = tools[tool_name](message)
            if answer is None:
                continue
            reply, _ = answer
            if brain.action_context is not None:
                outcome = "waiting"
            elif re.match(r"^(?:Booked|Cancelled) appointment #", reply):
                outcome = "action"
            else:
                outcome = "blocked"
            return AgentResult(self.name, answer, outcome)
        return None


class AttachmentAgent(SpecialistAgent):
    name = "Documents and images"
    role = "Answer questions using the currently attached image or document."
    def handle(self, message, brain, tools):
        context = brain.attachment_context
        if not context or not brain.is_attachment_followup(message):
            return None
        if re.match(r"^(?:please\s+)?(?:book|schedule|cancel|create|add)\b", message, re.I):
            return None
        try:
            answer = tools["attachment_answer"](message, context, brain)
            brain.attachment_history.extend([
                {"role": "user", "content": message}, {"role": "assistant", "content": answer}
            ])
            brain.attachment_history = brain.attachment_history[-6:]
            return AgentResult(self.name, (answer, None), "done")
        except RuntimeError as exc:
            return AgentResult(self.name, (str(exc), None), "blocked")


class ConversationAgent(SpecialistAgent):
    name = "Conversation"
    role = "Handle general conversation with Llama and saved conversational context."
    def handle(self, message, brain, tools):
        if not brain.is_general(message, tools["patients"]()):
            return None
        reply = brain.general_reply(message)
        return AgentResult(self.name, (reply, None), "unverified")


class ClinicRecordsAgent(SpecialistAgent):
    name = "Gym records"
    role = "Resolve patient records, appointments, trainer information, and physical therapy gym insights."
    def handle(self, message, brain, tools):
        plan = brain.plan(message, tools["patients"]())
        answer = tools["execute_plan"](plan, message)
        brain.remember(plan)
        blocked = (
            plan["intent"] in ("unknown", "schedule_appointment", "cancel_appointment", "clinical_advice")
            or (plan["intent"] == "patient_lookup" and plan["patient_status"] != "resolved")
            or (plan["intent"] == "appointments" and (
                plan["patient_status"] in ("ambiguous", "not_found")
                or not (plan["date"] or plan["patient_id"] or re.search(
                    r"\b(?:next|upcoming|future)\b", message, re.I
                ))
            ))
            or (plan["intent"] == "check_availability" and not (plan["date"] and plan["time"]))
        )
        return AgentResult(self.name, answer, "blocked" if blocked else "done")


class ReviewAgent:
    name = "Reviewer"
    role = "Check requested actions and results before the coordinator continues."

    def review(self, message, result, brain, tools):
        if result.outcome == "waiting":
            return "waiting"
        action = re.match(
            r"^(?:please\s+|(?:can|could|would) you (?:please )?)?(book|schedule|cancel)\b",
            message, re.I,
        )
        if result.outcome == "action":
            expected = "Cancelled" if action and action.group(1).lower() == "cancel" else (
                "Cancelled" if result.answer[0].startswith("Cancelled") else "Booked"
            )
            reply = result.answer[0]
            if not re.fullmatch(expected + r" appointment #\d+\.", reply.strip()):
                result.answer = (
                    "I couldn't verify the change. Check Appointments before retrying.",
                    result.answer[1],
                )
                return "blocked"
            return "done" if tools["verify_action"](reply) else "blocked"
        return result.outcome


class AgentCoordinator:
    def __init__(self):
        self.memory = MemoryAgent()
        self.navigation = NavigationAgent()
        self.knowledge = KnowledgeRetrievalAgent()
        self.scheduling = SchedulingAgent()
        self.attachments = AttachmentAgent()
        self.conversation = ConversationAgent()
        self.records = ClinicRecordsAgent()
        self.reviewer = ReviewAgent()

    @property
    def agent_names(self):
        return [agent.name for agent in (
            self.memory, self.navigation, self.knowledge, self.scheduling, self.records,
            self.attachments, self.conversation, self.reviewer,
        )]

    def plan(self, message, brain):
        return brain.task_steps(message)

    def plan_agent(self, message, brain):
        if re.search(r"\b(?:remember|memory|note)\b", message, re.I):
            return self.memory.name
        if brain.attachment_context and brain.is_attachment_followup(message):
            return self.attachments.name
        if re.search(r"\b(?:book|schedule|cancel|appointment|availability|slot)\b", message, re.I):
            return self.scheduling.name
        if brain.is_general(message):
            return self.conversation.name
        return self.records.name

    def dispatch(self, message, brain, tools):
        for agent in (
            self.memory, self.navigation, self.knowledge, self.attachments, self.scheduling,
            self.conversation, self.records,
        ):
            result = agent.handle(message, brain, tools)
            if result is not None:
                result.outcome = self.reviewer.review(message, result, brain, tools)
                return result
        raise RuntimeError("No specialist agent could handle this request.")
