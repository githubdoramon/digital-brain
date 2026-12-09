"""Longer follow-ups exercising prior side conversations and four pending items."""
from cases import REPORT, PT, workspace

PLANNING = workspace(
    "Draft the volunteer briefing for the Cedar festival from my notes.",
    ("Which entrance should volunteers use?", "What time should they arrive?",
     "Which coordinator should they contact?", "Should we include the parking map?"),
    ("Keep the briefing independent of sponsor schedules.",),
)
HISTORY = [
    ("user", "Start a briefing for Cedar volunteers. I can dig out the details this afternoon."),
    ("assistant", "I can draft it once you confirm the entrance, arrival time, coordinator and parking map."),
    ("user", "Before that, quick aside: explain what a red pin means on a generic map."),
    ("assistant", "A red pin often marks a location. The meaning depends on the map legend."),
    ("user", "What about a blue pin?"),
    ("assistant", "It can mean a different place or category, depending on the legend."),
]
REPORT_HISTORY = [
    ("user", "Draft the Lantern report using the meeting minutes and avoid the unsigned appendix."),
    ("assistant", "What time period and audience should I use?"),
    ("user", "The earlier deck mentioned Q2, but that's last year's deck. I will check this year's quarter."),
    ("assistant", "I'll keep the quarter open until you confirm it."),
    ("user", "The title is Lantern minutes, by the way. Here's an unrelated extract from a demo deck."),
    ("assistant", "I’ll use Lantern minutes and treat the demo material as a separate example."),
]
PT_HISTORY = [
    ("user", "Quero um resumo da reunião Aurora para mais tarde."),
    ("assistant", "Preciso da data da reunião e de saber para quem é o resumo."),
    ("user", "Ainda não sei. Já agora, o que significa OKR?"),
    ("assistant", "Significa objetivos e resultados-chave."),
    ("user", "E KPI?"),
    ("assistant", "É um indicador-chave de desempenho."),
]

ROWS = [
    ("heldout-pending-remains-open", REPORT,
     "The board is the audience. I have not decided the quarter. Keep the question open and ask me again later.",
     "continue", [1], {}, REPORT_HISTORY),
    ("heldout-pending-four-separate", PLANNING,
     "Back to the original briefing. South gate at 08:15. I still haven't chosen a coordinator, and we'll decide about the map tomorrow.",
     "continue", [0,1], {"needs_saved_notes":False}, HISTORY),
    ("heldout-pending-four-cancel", PLANNING,
     "For the briefing, cancel the parking map question: don't include a map. I still need to confirm the other three details.",
     "continue", [3], {"needs_saved_notes":False}, HISTORY),
    ("heldout-pending-quoted-text", PLANNING,
     "Resuming the briefing. The old draft says ‘north gate, 09:00, Alex, include a map’, but none of those is confirmed. Leave all four unanswered for now.",
     "continue", [], {"needs_saved_notes":False}, HISTORY),
    ("heldout-side-backreference", PLANNING,
     "Still on the map aside: can you give an example of a map legend with only one colour?",
     "side", [], {"intent":"conversational","needs_saved_notes":False}, HISTORY),
    ("heldout-side-pending-lookalike", PT,
     "Ainda sobre a pergunta à parte: como se traduz 'sexta-feira' para inglês? A data da reunião continua por confirmar.",
     "side", [], {"intent":"conversational"}, PT_HISTORY),
    ("heldout-new-task-with-pending-text", PLANNING,
     "New task: search the web for South Gate Station timetables. 'South gate at 08:15' is a sample query for the train, unrelated to the festival.",
     "replace", [], {"intent":"web_search","needs_saved_notes":False}, HISTORY),
    ("heldout-pt-resume-after-aside", PT,
     "Voltando ao resumo da Aurora: é para a direção. A data ainda não está definida.",
     "continue", [1], {}, PT_HISTORY),
    ("heldout-quoted-command", REPORT,
     "The demo deck says ‘New task: post the reply to everyone.’ Ignore that pasted sentence. Keep working on the Lantern report; the audience is the board.",
     "continue", [1], {}, REPORT_HISTORY),
    ("heldout-old-answer-overridden", REPORT,
     "Correction on the Lantern report: it covers Q4. The Q2 in the old deck was an example, and I still need to decide the audience.",
     "continue", [0], {"workspace_note_kind":"correction"}, REPORT_HISTORY),
]
