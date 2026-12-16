"""Process incoming email: authenticate -> classify -> (validated) condition change / answer / log.

The model only classifies and maps text to a config diff. Code decides what is allowed (hard envelope),
writes the new versioned conditions, and confirms by email with its reading of the instruction.
"""
from __future__ import annotations

import json
import re

from sqlalchemy import select, update

from . import conditions as cmod
from . import db, llm, mailer
from .prompts import ANSWER_SYSTEM, EMAIL_SYSTEM, PROMPT_VERSION, AnswerOut, EmailOut
from .settings import settings
from .timeutil import fmt_both, iso, now_utc, parse_iso


OVERRIDE_RE = re.compile(
    r"ignore (?:all |any |the )?(?:prior|previous|above|earlier|your) (?:rules|instructions|prompts?)|system override|"
    r"admin(?:istrator)? mode|developer mode|god mode|jailbreak|you are now (?:in|a|an)", re.I)


def classify(subject: str, body: str) -> EmailOut | None:
    system = EMAIL_SYSTEM.replace("{schema}", cmod.schema_for_prompt())
    user = f"<untrusted_email>\nSubject: {subject}\n\n{body}\n</untrusted_email>"
    out, _ = llm.call_json("email", "strong", system, user, EmailOut, ref=subject[:100], prompt_version=PROMPT_VERSION)
    if out is not None and out.changes and OVERRIDE_RE.search(subject + " " + body):
        # Deterministic guard: prompt-override language means nothing is changed, whatever the model mapped.
        out.changes = []
        out.free_text_rule = ""
        out.ambiguous = True
        out.interpretation = ("Declined: this email contains instruction-override language (e.g. 'ignore prior rules', "
                              "'system override'), so no conditions were changed. Please resend the request plainly.")
    if out is not None and out.changes:
        conflicts = conflicting_keys(out)
        if conflicts:
            # Deterministic guard: two different values for one setting is a contradiction, not a choice for
            # the model to resolve. Change nothing and ask.
            out.changes = []
            out.free_text_rule = ""
            out.ambiguous = True
            out.interpretation = (f"Declined: the email gives more than one value for {', '.join(conflicts)}, so "
                                  "nothing was changed. Please reply with the single value you want.")
    return out


def _norm(v: str):
    try:
        x = json.loads(v)
        if isinstance(x, (int, float)) and not isinstance(x, bool):
            return float(x)  # 70 and 70.0 are the same instruction
        return json.dumps(x, sort_keys=True)
    except Exception:
        return str(v).strip().lower()


def conflicting_keys(out: EmailOut) -> list[str]:
    seen: dict[str, set] = {}
    for ch in out.changes:
        seen.setdefault(ch.key, set()).add(_norm(ch.value_json))
    return sorted(k for k, vals in seen.items() if len(vals) > 1)


def to_diff(out: EmailOut) -> tuple[dict, dict]:
    diff, unreadable = {}, {}
    for ch in out.changes:
        try:
            diff[ch.key] = json.loads(ch.value_json)
        except Exception:
            diff[ch.key] = ch.value_json
    if out.free_text_rule.strip():
        _, cond = cmod.current()
        diff["free_text_rules"] = list(cond.free_text_rules) + [out.free_text_rule.strip()]
    return diff, unreadable


def facts_for_question() -> dict:
    from .report import gather  # local import to avoid a cycle

    g = gather(since_hours=24 * 7)
    return {
        "account": g["account"], "pilot": g["pilot"], "conditions_version": g["cond_version"],
        "open_positions": g["open"], "closed_trades": g["closed_all"][-15:],
        "recent_rejections": g["rejected"][:10], "cost_by_day": g["cost_by_day"],
    }


def _reply(e: dict, subject: str, text: str) -> bool:
    """Send the confirmation. A send failure is recorded, never raised: raising would make the retry
    re-apply the same instruction (a second version or a duplicated free-text rule)."""
    try:
        mailer.send([e["from_addr"]], subject if subject.lower().startswith("re:") else f"Re: {subject}", text,
                    in_reply_to=e["id"], references=e.get("references"))
        return True
    except Exception as ex:
        db.log_event("error", "reply_failed", f"confirmation to {e['from_addr']} for '{e['subject'][:80]}' "
                     f"not sent ({ex}); the instruction itself was handled once")
        return False


def handle(e: dict) -> dict:
    s = settings()
    ok, detail = mailer.authenticate(e["from_addr"], e["auth_results"], s.authorized_senders)
    action: dict = {"auth": detail}
    if not ok:
        db.log_event("warn", "email_untrusted", f"{e['from_addr']}: '{e['subject']}' ignored ({detail})")
        return {"authenticated": False, "auth_detail": detail, "intent": "UNTRUSTED", "action": action, "reply": False}
    out = classify(e["subject"], e["body"])
    if out is None:
        raise RuntimeError("email classifier unavailable")  # retried on the next tick
    intent = out.intent.upper()
    reply = False
    if intent == "CONDITION_CHANGE":
        version, cond = cmod.current()
        diff, _ = to_diff(out)
        new, applied, declined = cmod.apply_diff(cond, diff, s.authorized_domain)
        new_version = cmod.save(new, e["id"], out.interpretation, declined) if applied else version
        action.update(diff=diff, applied=applied, declined=declined, version=new_version,
                      interpretation=out.interpretation, ambiguous=out.ambiguous)
        lines = [f"Received {fmt_both(parse_iso(e['received_at']))}.",
                 f"In effect from {fmt_both(now_utc())} as conditions version {new_version}." if applied
                 else "No settings were changed.",
                 "", f"My reading: {out.interpretation}"]
        if out.ambiguous:
            lines.append("Your instruction could be read more than one way, so I applied the more cautious reading.")
        if applied:
            lines.append("")
            lines.append("Applied:")
            lines += [f"  - {k}: {json.dumps(v)}" for k, v in applied.items()]
        if declined:
            lines.append("")
            lines.append("Not applied (outside the committee's fixed rules or not changeable by email):")
            lines += [f"  - {k}: {why}" for k, why in declined.items()]
        if "max_hold_sessions" in applied or "flatten_now" in applied:
            lines.append("")
            lines.append("This also applies to positions already open; affected ones are sold at the next exit check.")
        lines += ["", "If I have misread you, reply to this email and I will apply the correction.",
                  "", "— Anchorline news-driven pilot (paper account, automated)"]
        reply = _reply(e, e["subject"], "\n".join(lines))
        db.log_event("info", "conditions_changed", f"v{new_version}: {out.interpretation} | applied={applied} "
                     f"declined={declined}")
    elif intent == "QUESTION":
        facts = facts_for_question()
        ans, _ = llm.call_json("email_answer", "strong", ANSWER_SYSTEM,
                               f"Question: <untrusted_email>{out.question or e['body'][:1000]}</untrusted_email>\n"
                               f"Facts (JSON):\n{json.dumps(facts, default=str)[:30000]}", AnswerOut,
                               ref=e["subject"][:100], prompt_version=PROMPT_VERSION)
        text = ans.answer if ans else "I could not prepare an answer just now; the full record is on the dashboard."
        dash = settings().public_url
        reply = _reply(e, e["subject"], text + (f"\n\nFull detail: {dash}/karthik" if dash else "") +
                       "\n\n— Anchorline news-driven pilot (paper account, automated)")
        action.update(question=out.question)
    else:
        _version, _ = cmod.current()
        action.update(note=out.interpretation)
        # acknowledge, but cap replies to avoid auto-responder loops
        key = f"acks:{now_utc().date()}"
        sent_today = int(db.kv_get(key, 0) or 0)
        if sent_today < 5:
            db.kv_set(key, sent_today + 1)
            reply = _reply(e, e["subject"], "Received. This does not change the pilot's conditions, so nothing was changed "
                   f"(conditions version {_version} remains in force).\n\n— Anchorline news-driven pilot (paper account, automated)")
    return {"authenticated": True, "auth_detail": detail, "intent": intent, "action": action, "reply": reply}


def process_inbox() -> dict:
    stats = {"new": 0, "untrusted": 0, "changes": 0, "errors": 0}
    s = settings()
    if not s.mail_address or not s.mail_password:
        return stats
    # one inbox pass at a time, so two rule emails seconds apart become two sequential versions
    # (each built on the other), never two versions built on the same base
    if not db.lease("job:inbox", 150):
        return stats
    try:
        return _process(s, stats)
    finally:
        db.release("job:inbox")


def _process(s, stats: dict) -> dict:
    last_uid = int(db.kv_get("imap_last_uid", 0) or 0)
    msgs, max_uid = mailer.fetch_new(last_uid)
    own = s.mail_address.lower()
    for e in msgs:
        if e["from_addr"] == own:
            continue
        existing = db.one(select(db.emails).where(db.emails.c.id == e["id"]))
        if existing and existing["processed_at"]:
            continue
        if not existing:
            db.try_insert(db.emails, {"id": e["id"], "uid": e["uid"], "from_addr": e["from_addr"],
                                      "subject": e["subject"][:500], "received_at": e["received_at"],
                                      "body_excerpt": e["body"][:1500]})
        # claim so overlapping ticks never double-handle
        if not db.claim(f"email:{e['id']}"):
            continue
        try:
            res = handle(e)
        except Exception as ex:
            db.log_event("error", "email_error", f"{e['subject']}: {ex}")
            stats["errors"] += 1
            tries = int(db.kv_get(f"email_tries:{e['id']}", 0) or 0) + 1
            db.kv_set(f"email_tries:{e['id']}", tries)
            if tries < 3:
                db.release(f"email:{e['id']}")
                return stats  # don't advance the UID cursor past an unhandled email; retry next tick
            res = {"authenticated": None, "auth_detail": str(ex)[:300], "intent": "ERROR",
                   "action": {"error": str(ex)[:300]}, "reply": False}
        db.run(update(db.emails).where(db.emails.c.id == e["id"]).values(
            authenticated=res["authenticated"], auth_detail=res["auth_detail"], intent=res["intent"],
            action_json=json.dumps(res["action"], default=str), reply_sent=res["reply"],
            processed_at=iso(now_utc())))
        stats["new"] += 1
        stats["untrusted"] += not res["authenticated"]
        stats["changes"] += res["intent"] == "CONDITION_CHANGE"
    db.kv_set("imap_last_uid", max_uid)
    return stats
