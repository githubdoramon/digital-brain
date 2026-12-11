"""Synthetic and fixed ground truth for the LangWatch router benchmark."""


def workspace(goal, pending=(), notes=()):
    return {
        "goal": goal, "goal_sent_at": "2026-12-07T10:00:00+00:00", "timezone": "Europe/Lisbon",
        "notes": [{"kind": "instruction", "text": text} for text in notes], "pending": list(pending),
    }


REPORT = workspace("Prepare a report on the Lantern meeting from my documents.",
                   ("Which quarter should the report cover?", "Who will read the report?"))
LUNCH = workspace("Draft a lunch invitation for the team.",
                  ("Which day should I suggest?", "What time should I suggest?"))
DOCS = workspace("Compare the signed Cedar agreements in my documents.",
                 ("Do we include the renewal annex?",), ("Only compare signed versions.",))
PEOPLE = workspace("Find the contact details for the Alex I met at Cedar.",
                   ("Which Alex did you mean?", "Do you need a phone number or email?"))
PT = workspace("Faz um resumo da reunião Aurora a partir das minhas notas.",
               ("Qual foi a data da reunião?", "Para quem é o resumo?"))
PLAN = workspace("Help choose a format for our invite.", notes=(
    "For this invite 'sparrow' means a three-line text and 'heron' means a full-page PDF.",
))
LIMIT = workspace("Draft a welcome note for the Cedar team.", notes=(
    "When I say 'usual limits', use at most two sentences and omit compensation.",
))
FLAGS = workspace("Compare two locations for the team offsite.", ("Which office is the starting point?",), (
    "In the current discussion 'Harbor' means the Porto office and 'Kite' means the Coimbra office.",
))
EMPTY = workspace("Write a short thank-you note for the Lantern team.")
SPLIT = workspace("Compare the Atlas and Beacon proposals from my stored documents.", (), (
    "For this comparison Atlas is shorthand for the solar project and Beacon is the wind project.",
))

RAW = [
    # ID, workspace, user message, relation, pending indexes, extra expected labels, earlier dialogue.
    ("continue-report-one", REPORT, "Use Q3 for the report.", "continue", [0], {"workspace_note_kind":"instruction"}, []),
    ("continue-report-both", REPORT, "Use Q3, and write it for the board.", "continue", [0,1], {}, []),
    ("continue-report-audience-only", REPORT, "The board will read it. Leave the dates open.", "continue", [1], {}, []),
    ("continue-report-progress", REPORT, "Any progress on the report?", "continue", [], {}, []),
    ("continue-report-correct", REPORT, "Correction: Q4, not Q3. The audience is unchanged.", "continue", [0], {"workspace_note_kind":"correction"}, []),
    ("continue-report-new-tool", REPORT, "For this report, also search the web for current industry benchmarks.", "continue", [], {"intent":"web_search","pre_resolve_contacts":False}, []),
    ("continue-report-documents", REPORT, "Find the signed Lantern minutes in my documents and use them in the report.", "continue", [], {"intent":"memory_search","pre_resolve_contacts":False}, []),
    ("continue-do-not-count-quote", REPORT, "An old email quoted 'Q2 and the board'; that answer is obsolete. Keep working on the draft.", "continue", [], {}, []),
    ("continue-report-hypothetical", REPORT, "If we use Q3, would it fit on one page? I haven't picked a quarter yet.", "continue", [], {}, []),
    ("continue-answer-specific-yes", DOCS, "Yes, include it.", "continue", [0], {"needs_saved_notes":False}, [("assistant","Should I include the renewal annex in the comparison?")]),
    ("continue-cancel-pending", DOCS, "Drop the question about including the renewal annex. Compare just the two main agreements.", "continue", [0], {"intent":"memory_search","needs_saved_notes":False}, []),
    ("continue-reported-not-answer", DOCS, "Someone suggested including the annex, but I haven't decided. Keep comparing the main texts.", "continue", [], {"needs_saved_notes":False}, []),
    ("continue-lunch-time-only", LUNCH, "At 12:30 for lunch. I'm still checking which day.", "continue", [1], {}, []),
    ("continue-lunch-correction", LUNCH, "Actually Thursday, not Tuesday. Keep 12:30 for the invite.", "continue", [0,1], {"workspace_note_kind":"correction"}, []),
    ("continue-lunch-day-only", LUNCH, "Thursday works for lunch.", "continue", [0], {}, []),
    ("continue-contact-one", PEOPLE, "Alex Carter from Cedar, for the same lookup.", "continue", [0], {"intent":"contact_lookup","pre_resolve_contacts":True}, []),
    ("continue-contact-both", PEOPLE, "I meant Alex Carter from Cedar. I only need his email.", "continue", [0,1], {"intent":"contact_lookup","pre_resolve_contacts":True}, []),
    ("continue-pt-both", PT, "Foi na sexta-feira passada. O resumo é para a direção.", "continue", [0,1], {}, []),
    ("continue-pt-hold-date", PT, "O resumo é para a Leonor; ainda não confirmei a data da reunião.", "continue", [1], {"pre_resolve_contacts":False}, []),
    ("continue-pt-no-reply", PT, "A data que estava no e-mail era só um exemplo. Continua com o resumo, mas não assumas a data.", "continue", [], {}, []),
    ("continue-short-no-pending", EMPTY, "Make the thank-you note warmer and a bit shorter.", "continue", [], {"intent":"conversational"}, []),
    ("side-short-explicit", REPORT, "Quick aside: what does EBITDA mean?", "side", [], {"intent":"conversational"}, []),
    ("side-independent-web", REPORT, "Side question: look up today's cinema listings in Lisbon.", "side", [], {"intent":"web_search","pre_resolve_contacts":False}, []),
    ("side-yes-previous-aside", REPORT, "Yes, the animated one.", "side", [], {}, [("user","Quick aside, suggest a film."),("assistant","Do you mean the animated film?")]),
    ("side-pending-lookalike", REPORT, "Side question: what does Q3 mean in a fiscal year?", "side", [], {"intent":"conversational"}, []),
    ("side-lunch-lookalike", LUNCH, "Unrelated question: is Thursday a public holiday in Portugal this week?", "side", [], {"intent":"web_search"}, []),
    ("side-time-lookalike", LUNCH, "Unrelated question: is 12:30 p.m. before noon?", "side", [], {"intent":"conversational"}, []),
    ("side-lookup", REPORT, "Quick aside, what's Maya Flores's phone number?", "side", [], {"intent":"contact_lookup","pre_resolve_contacts":True}, []),
    ("side-follows-detour", DOCS, "Can you give another example of that?", "side", [], {"needs_saved_notes":False}, [("user","Quick aside: explain a metaphor."),("assistant","A metaphor is a comparison, such as time is a river.")]),
    ("side-pt-relative", PT, "Uma pergunta à parte: o que quer dizer 'ata' neste contexto?", "side", [], {"intent":"conversational"}, []),
    ("side-pt-same-date", PT, "Nada a ver com o resumo: como se diz sexta-feira em francês?", "side", [], {"intent":"conversational"}, []),
    ("side-non-english-unrelated", REPORT, "Petite parenthèse : traduis 'meeting' en français.", "side", [], {"intent":"conversational"}, []),
    ("side-standalone-no-cue", EMPTY, "What is the difference between jam and marmalade?", "side", [], {"intent":"conversational"}, []),
    ("new-personal-trip", REPORT, "New task: find my train tickets in my stored travel documents.", "replace", [], {"intent":"memory_search","pre_resolve_contacts":False}, []),
    ("new-count", REPORT, "Switch topics. Count my Cedar meetings last month in my records.", "replace", [], {"intent":"data_query","pre_resolve_contacts":False}, []),
    ("new-contact-edit", PEOPLE, "New task: update Casey Lee's contact email to casey@example.test.", "replace", [], {"intent":"contact_update"}, []),
    ("new-pt-records", PT, "Novo assunto: encontra nos meus documentos o recibo do comboio para Coimbra.", "replace", [], {"intent":"memory_search","pre_resolve_contacts":False}, []),
    ("new-pt-home", PT, "Esquece o resumo. Liga as luzes da sala.", "replace", [], {"intent":"home_control","pre_resolve_contacts":False}, []),
    ("new-similar-terms", REPORT, "Drop the Lantern report. I need a new report on Cedar's Q3 meeting instead.", "replace", [], {"intent":"memory_search"}, []),
    ("new-pending-lookalike", LUNCH, "Forget the previous task. Book no lunch; draft a thank-you message for the Thursday volunteers.", "replace", [], {"intent":"conversational"}, []),
    ("new-shell", LUNCH, "New task: run df -h on the backup server.", "replace", [], {"intent":"system_command","pre_resolve_contacts":False}, []),
    ("new-skill", REPORT, "New task: run my newsletter-export skill.", "replace", [], {"intent":"skill_execution","pre_resolve_contacts":False}, []),
    ("new-notes-unneeded", DOCS, "New task: find my dentist appointments from last year.", "replace", [], {"intent":"memory_search","needs_saved_notes":False}, []),
    ("notes-invite-alias", PLAN, "For this invite, go with the sparrow version.", "continue", [], {"needs_saved_notes":True}, []),
    ("notes-invite-visible", PLAN, "For this invite, go with the sparrow version.", "continue", [], {"needs_saved_notes":False,"intent":"conversational"}, [("assistant","The sparrow version is the three-line invite; the heron version is a PDF.")]),
    ("notes-irrelevant-aside", PLAN, "Side question: where do sparrows migrate in winter?", "side", [], {"needs_saved_notes":False}, []),
    ("notes-limits-answer-only", LIMIT, "Make the Cedar welcome note warmer, using the usual limits.", "continue", [], {"needs_saved_notes":False,"intent":"conversational"}, []),
    ("notes-relevant-to-intent", PLAN, "Make the heron version for this invite.", "continue", [], {"needs_saved_notes":True}, []),
    ("notes-linguistic-alias-pending", FLAGS, "Use Kite as the starting office.", "continue", [0], {"needs_saved_notes":False}, []),
    ("notes-alias-both-sides", SPLIT, "Drop the wind project from the active comparison and find the signed document for the other one.", "continue", [], {"needs_saved_notes":True,"intent":"memory_search"}, []),
    ("notes-standalone-similar", SPLIT, "Quick aside: how do solar panels work?", "side", [], {"needs_saved_notes":False,"intent":"conversational"}, []),
    ("notes-concern-hidden-referent", FLAGS, "Does Harbor have room for 20 people, for the same offsite?", "continue", [], {"needs_saved_notes":True}, []),
]


# Project discussion research. Score source coverage as well as continuity. A mention
# in a quotation or in a scheduling cue can be incidental to the requested evidence.
DISCUSSION = workspace("Establish which packaging specification the Finch team approved.")
REVIEW = [("user", DISCUSSION["goal"]),
          ("assistant", "The review notes describe a proposed thickness. Approval is still open.")]


def research_labels(*sources):
    return {"intent": "memory_search", **{
        f"read_{source}": source in sources
        for source in ("event", "message", "teams", "telegram", "whatsapp")
    }}


RAW.extend([
    ("research-later-exchange", DISCUSSION,
     "That was the proposal. Can you reconcile the review notes with what the group agreed on WhatsApp?",
     "continue", [], research_labels("event", "message", "whatsapp"), REVIEW),
    ("research-reply-after-detour", DISCUSSION,
     "Para fechar a questão da espessura, o que ficou combinado no grupo de Telegram?",
     "continue", [], research_labels("message", "telegram"),
     [*REVIEW, ("user", "Como se traduz cardboard?"), ("assistant", "Cartão.")]),
    ("research-channel-unspecified", DISCUSSION,
     "Which version survived the discussion? Check the group messages; I can’t remember which app we used.",
     "continue", [], research_labels("message"), REVIEW),
    ("research-exact-message", DISCUSSION,
     "Give me the exact wording of the Teams message approving the thickness.",
     "continue", [], research_labels("message", "teams"), REVIEW),
    ("research-channel-correction", DISCUSSION,
     "I gave you the wrong channel. The approval is in Telegram. Skip WhatsApp.",
     "continue", [], research_labels("message", "telegram"),
     [*REVIEW, ("user", "Check WhatsApp for the approval."), ("assistant", "I found no matching exchange.")]),
    ("research-resume-after-interruption", DISCUSSION,
     "The archive is available again. Can you finish the Telegram part?",
     "continue", [], research_labels("message", "telegram"),
     [*REVIEW, ("assistant", "I could verify the review notes. I couldn’t finish checking Telegram.")]),
    ("research-phrase-on-detour", DISCUSSION,
     "Could you dig deeper into that distinction?",
     "side", [], {"intent": "conversational", "read_event": False, "read_message": False},
     [*REVIEW, ("user", "One aside: what is the difference between a flute and a ridge in cardboard?"),
      ("assistant", "A flute refers to the corrugated layer; a ridge is one of its raised features.")]),
    ("research-replaced-with-similar-topic", DISCUSSION,
     "Set the specification question aside. I need a new list of all next month's supplier meetings.",
     "replace", [], {"intent": "data_query", "read_event": True, "read_message": False}, REVIEW),
])


STANDALONE = [
    ("standalone-joke", "Tell me a short joke about a database.", "conversational", False),
    ("standalone-durable-disclosure", "I prefer scheduling meetings in the morning.", "conversational", False),
    ("standalone-personal-preference", "Do you remember what time I prefer for my meetings?", "memory_search", False),
    ("standalone-relative-document", "Find my daughter's latest prescription in my documents.", "memory_search", True),
    ("standalone-meeting-no-distraction", "What did I discuss in my last meeting with Alex Carter? I'm meeting Dana Lewis later.", "memory_search", True),
    ("standalone-count", "How many meetings did I attend last week?", "data_query", False),
    ("standalone-discover-who", "Who did I meet with the most this year by number of meetings?", "data_query", False),
    ("standalone-contact-read", "What's Maya Flores's email address?", "contact_lookup", True),
    ("standalone-contact-edit", "Change Maya Flores's email address to maya@example.test.", "contact_update", None),
    ("standalone-current-news", "Search online for this week's headlines about European rail.", "web_search", False),
    ("standalone-home", "Turn off the kitchen lights.", "home_control", False),
    ("standalone-skill", "Run my named expense-export skill script.", "skill_execution", False),
    ("standalone-shell", "Run df -h on the backup server.", "system_command", False),
    ("standalone-unknown-file", "Generate a downloadable PDF with this text: Welcome aboard.", "unknown", False),
    ("standalone-pt-memory", "Procura nos meus documentos a receita mais recente da minha filha.", "memory_search", True),
    ("standalone-pt-contact", "Qual é o contacto telefónico da Leonor Silva?", "contact_lookup", True),
]

# Each row represents exactly one model call. Separate replays expose saved notes and score the
# decisions affected by that added context. Intent/Boolean labels for ambiguous cases are omitted.
SECOND = {
    "notes-invite-alias": {"intent": "conversational","pre_resolve_contacts":False},
    "notes-relevant-to-intent": {"intent": "unknown","pre_resolve_contacts":False},
    "notes-alias-both-sides": {"intent": "memory_search","pre_resolve_contacts":False},
    "notes-concern-hidden-referent": {},
    "notes-limits-answer-only": {"intent": "conversational","pre_resolve_contacts":False},
}


def cases():
    for key, text, intent, contact in STANDALONE:
        labels = {"intent": intent}
        if contact is not None:
            labels["pre_resolve_contacts"] = contact
        yield key, text, [], None, False, labels
    for key, ws, text, relation, answered, extra, history in RAW:
        labels = {"workspace_relation": relation, **extra, **{
            f"addressed_pending_{i}": i in answered
            for i, _ in enumerate(ws["pending"])
        }}
        turns = [{"role": role, "content": content} for role, content in history]
        yield key, text, turns, ws, False, labels
        if ws["notes"]:
            replay = dict(labels, **SECOND.get(key, {}))
            replay.pop("needs_saved_notes", None)
            yield key + "--with-notes", text, turns, ws, True, replay
