"""Private, content-free work decisions and owner responses. Never model inputs."""

import os
from collections import Counter, defaultdict
from uuid import uuid4

import intelligence_work_roles as roles
from llm_policy import is_muse_glimmer


def prediction(vote, primary, route):
    # The smart review schema emits a decision, not a calibrated probability.
    # Do not record arbitrary provider strings or manufacture missing scores.
    model = os.getenv("LLM_CHAT_MODEL_SMART")
    return {
        "prediction_id": str(uuid4()),
        "threshold": roles.AGREEMENT_THRESHOLD,
        "actor": vote.actor if vote else None,
        "score": vote.score if vote else None,
        "smart_model": "muse-glimmer" if is_muse_glimmer(model) else "other",
        "decision_model": (
            "openchoice" if vote.model.rsplit("/", 1)[-1].lower() == "openchoice" else "other"
        )
        if vote
        else None,
        "primary_decision": primary,
        "route": route,
        "second_actor": None,
        "skipped_addressee_check": False,
    }


def record(cur, owner, proposal_id, phase, trace):
    if not trace:
        return
    cur.execute(
        """INSERT INTO intelligence_work_predictions
           (prediction_id,user_email,proposal_id,phase,threshold,actor,score,smart_model,
            decision_model,primary_decision,route,second_actor,final_decision,skipped_addressee_check)
           VALUES (%(prediction_id)s,%(owner)s,%(proposal)s,%(phase)s,%(threshold)s,%(actor)s,
            %(score)s,%(smart_model)s,%(decision_model)s,%(primary_decision)s,%(route)s,
            %(second_actor)s,%(final_decision)s,%(skipped_addressee_check)s)
           ON CONFLICT (prediction_id) DO NOTHING""",
        {**trace, "owner": owner, "proposal": proposal_id, "phase": phase},
    )


def answer(cur, owner, proposal_id, *, accepted, assignee, reason):
    if accepted:
        label = "accepted_owner" if assignee == "user" else "accepted_other"
    else:
        label = reason or "dismissed"
    cur.execute(
        """INSERT INTO intelligence_work_answers (user_email,proposal_id,answer)
           VALUES (%s,%s,%s) ON CONFLICT (proposal_id) DO NOTHING""",
        (owner, proposal_id, label),
    )


def _compare(counts, field, prediction, actual):
    """Accuracy denominators include only decisions with a graded answer."""
    if prediction is None:
        counts[field + "_abstained"] += 1
        return
    counts[field + "_graded"] += 1
    if prediction == actual:
        counts[field + "_correct"] += 1
    elif prediction:
        counts[field + "_false_owner"] += 1
    else:
        counts[field + "_missed_owner"] += 1


ANSWER_ACTOR = {
    "accepted_owner": "owner",
    "accepted_other": "other",
    "not_mine": "other",
    "already_done": "closed",
    "not_task": "none",
}


def _band(actor, score):
    if not actor:
        return "no_vote"
    if score is None:
        return "unscored"
    for boundary, name in (
        (0.95, "95_to_100"),
        (0.90, "90_to_under_95"),
        (0.85, "85_to_under_90"),
        (0.80, "80_to_under_85"),
    ):
        if score >= boundary:
            return name
    return "under_80"


def _metrics(counts):
    result = dict(counts)
    if n := result.pop("scored_labels", 0):
        result["mean_choice_score"] = round(result.pop("score_sum") / n, 4)
        result["scored_labels"] = n
    for field in ("choice", "choice_exact", "primary", "second", "final"):
        if n := counts[field + "_graded"]:
            result[field + "_accuracy"] = round(counts[field + "_correct"] / n, 4)
    return result


def summarize(rows):
    """Each row is one initial suggestion. Compare the same decision to the same answer."""
    totals = Counter()
    bands = defaultdict(Counter)
    routes = defaultdict(Counter)
    comparisons = Counter()
    skipped = Counter()
    thresholds = {cut: Counter() for cut in (0.80, 0.85, 0.90, 0.95)}
    for row in rows:
        label = row["answer"]
        totals["suggestions"] += 1
        totals[label or row["status"]] += 1
        actor = row["actor"]
        score = row["score"]
        band = _band(actor, score)
        groups = [totals, bands[band], routes[row["route"]]]
        if row["skipped_addressee_check"]:
            groups.append(skipped)
        if label in ANSWER_ACTOR:
            comparisons[(band, actor, row["primary_decision"], row["second_actor"], label)] += 1
        if score is not None:
            for cut, counts in thresholds.items():
                if score >= cut:
                    groups.append(counts)
        for group in groups:
            group["reviews"] += 1
            if row["skipped_addressee_check"]:
                group["skipped_addressee_check"] += 1
            if label not in ANSWER_ACTOR:
                continue
            if group is not totals:
                group[label] += 1
            if actor:
                group["choice_exact_graded"] += 1
                group["choice_exact_correct"] += int(actor == ANSWER_ACTOR[label])
            if score is not None:
                group["score_sum"] += score
                group["scored_labels"] += 1
            actual = label == "accepted_owner"
            group["labeled"] += 1
            group["owner" if actual else "not_open_owner_work"] += 1
            primary = row["primary_decision"]
            smart = None if primary in {"uncertain", "duplicate"} else primary == "owner_task"
            choice = None if actor is None else actor == "owner"
            _compare(group, "primary", smart, actual)
            _compare(group, "choice", choice, actual)
            _compare(group, "final", row["final_decision"] == "owner_task", actual)
            if second := row["second_actor"]:
                _compare(
                    group,
                    "second",
                    None if second in {"uncertain", "unsupported"} else second == "owner",
                    actual,
                )
            if smart is not None and choice is not None:
                group["paired"] += 1
                if smart != choice:
                    group["primary_wins" if smart == actual else "choice_wins"] += 1
                else:
                    group["both_correct" if smart == actual else "both_wrong"] += 1
    return {
        "totals": _metrics(totals),
        "score_bands": {k: _metrics(v) for k, v in bands.items()},
        "routes": {k: _metrics(v) for k, v in routes.items()},
        "skipped_addressee": _metrics(skipped),
        "at_or_above": {f"{k:.2f}": _metrics(v) for k, v in thresholds.items()},
        "comparisons": [
            {"band": b, "choice": c, "primary": p, "second": s, "answer": a, "count": n}
            for (b, c, p, s, a), n in comparisons.items()
        ],
    }


def scorecard(cur, owner, days=30):
    """Private read under the caller's owner binding. No record IDs leave the database."""
    import graph_projects

    params = {"owner": owner, "days": days}
    cur.execute(
        """SELECT phase,route,threshold,smart_model,decision_model,count(*) AS checks,
              count(score) AS scored,count(second_actor) AS second_reviews
           FROM intelligence_work_predictions
           WHERE user_email=%(owner)s AND recorded_at>=now()-%(days)s*interval '1 day'
           GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5""",
        params,
    )
    volumes = cur.fetchall()
    # Restrict scoring to the initial decision, before any new evidence, task edits or reply.
    # A proposal can have any number of rechecks. None get a second copy of the label.
    cur.execute(
        f"""SELECT d.actor,d.score,d.primary_decision,d.second_actor,d.final_decision,d.route,
                   d.skipped_addressee_check,d.smart_model,d.decision_model,d.threshold,
                   p.status,a.answer
            FROM intelligence_work_predictions d
            CROSS JOIN LATERAL (
                SELECT status FROM {graph_projects.PROPOSALS} v
                WHERE v.user_email=d.user_email AND v.proposal_id=d.proposal_id AND v.kind='task' OFFSET 0
            ) p
            LEFT JOIN intelligence_work_answers a ON a.proposal_id=d.proposal_id
                AND a.user_email=d.user_email AND a.answered_at>=d.recorded_at
            WHERE d.user_email=%(owner)s AND d.phase='initial'
              AND d.recorded_at>=now()-%(days)s*interval '1 day'""",
        params,
    )
    groups = {}
    for row in cur.fetchall():
        key = (row["smart_model"], row["decision_model"], row["threshold"])
        groups.setdefault(key, []).append(row)
    cohorts = [
        {"primary_model": smart, "choice_model": choice, "threshold": cut, **summarize(rows)}
        for (smart, choice, cut), rows in groups.items()
    ]
    cur.execute(
        """SELECT a.answer,count(*) AS answers,
               count(*) FILTER(WHERE d.prediction_id IS NULL) AS without_initial_prediction
           FROM intelligence_work_answers a LEFT JOIN intelligence_work_predictions d
             ON d.user_email=a.user_email AND d.proposal_id=a.proposal_id AND d.phase='initial'
           WHERE a.user_email=%(owner)s AND a.answered_at>=now()-%(days)s*interval '1 day'
           GROUP BY 1 ORDER BY 1""",
        params,
    )
    return {
        "days": days,
        "review_volume": volumes,
        "answers_in_window": cur.fetchall(),
        "initial_suggestions": cohorts,
    }


def installation_report():
    """Local operator report for the installation's original account only."""
    import db

    if not db.GRAPH_TASK_SCHEMA:
        raise RuntimeError("Graph required")
    with (
        db.get_conn(
            connect_timeout=5,
            options="-c default_transaction_read_only=on -c statement_timeout=8000 -c lock_timeout=800 -c jit=off",
        ) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SET LOCAL TIME ZONE 'UTC'")
        cur.execute("SELECT owner_email, now() AS captured FROM graph_installation_owner")
        row = cur.fetchone()
        owner = row["owner_email"]
        db.bind_graph_owner(cur, owner)
        cur.execute("SELECT set_config('brain.request_owner',%s,true)", (owner,))
        return {
            "captured": row["captured"].isoformat(),
            "current_threshold": roles.AGREEMENT_THRESHOLD,
            **scorecard(cur, owner),
        }
