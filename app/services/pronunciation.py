"""Pronunciation rules are applied on the backend right before text is sent
to the provider. Project-scoped rules win over global ones for the same term;
matching is case-insensitive on whole words/phrases. Rule locale must match
the voice locale (language part) or the rule is skipped."""

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PronunciationRule


def _apply_one(text: str, term: str, pronunciation: str) -> str:
    pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)
    return pattern.sub(pronunciation, text)


def apply_rules(text: str, rules: list[PronunciationRule], voice_language: str) -> str:
    """rules must be ordered project-scoped first; the first replacement of a
    term wins (already-replaced terms are not re-matched by design of ordering)."""
    seen_terms: set[str] = set()
    for rule in rules:
        if rule.locale.split("-")[0].lower() != voice_language.split("-")[0].lower():
            continue
        key = rule.term.lower()
        if key in seen_terms:
            continue  # project rule already applied for this term
        seen_terms.add(key)
        text = _apply_one(text, rule.term, rule.pronunciation)
    return text


async def load_rules(
    db: AsyncSession, user_id: str, project_id: str | None
) -> list[PronunciationRule]:
    """Project rules first, then global — apply_rules relies on this order."""
    stmt = select(PronunciationRule).where(PronunciationRule.user_id == user_id)
    if project_id:
        stmt = stmt.where(
            (PronunciationRule.project_id == project_id) | (PronunciationRule.project_id.is_(None))
        )
    else:
        stmt = stmt.where(PronunciationRule.project_id.is_(None))
    rules = list((await db.execute(stmt)).scalars())
    rules.sort(key=lambda r: r.project_id is None)  # project-scoped first
    return rules


async def apply_for_generation(
    db: AsyncSession, user_id: str, project_id: str | None, text: str, voice_language: str
) -> str:
    rules = await load_rules(db, user_id, project_id)
    return apply_rules(text, rules, voice_language)
