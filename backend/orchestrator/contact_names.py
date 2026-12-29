"""Owner-scoped identity matching for an already identified contact name."""

import string
from collections import defaultdict

from search_normalization import normalize_search_text as normalized


def _names(contact):
    for name in (contact.get("display_name"), *(contact.get("aliases") or [])):
        parts = normalized(name).split()
        if parts:
            yield parts


def _matched_length(stored, supplied, start=0):
    """Match the first part, then skip only stored parts, in order."""
    if stored[0] != supplied[start]:
        return 0
    pos = start + 1
    for part in stored[1:]:
        if pos == len(supplied):
            break
        if part == supplied[pos]:
            pos += 1
    return pos - start


def unique_target(contacts, name):
    """Every supplied token must fit one display name or one alias. Never rank ties."""
    target = normalized(name).split()
    if not target:
        return None
    matches = {
        c["contact_id"]: c
        for c in contacts
        if any(
            (len(target) > 1 or len(stored) == 1) and _matched_length(stored, target) == len(target)
            for stored in _names(c)
        )
    }
    return next(iter(matches.values())) if len(matches) == 1 else None


def mentions(contacts, text, first_names):
    """Keep the longest contiguous spelling per occurrence, including shared prefixes."""
    by_first = defaultdict(list)
    for c in contacts:
        for stored in _names(c):
            if len(stored) > 1 and stored[0] in first_names:
                by_first[stored[0]].append(stored)
    found = defaultdict(set)
    tokens = []
    punctuation = string.punctuation + "“”‘’"
    for word in normalized(text).split():
        # A list of separate people must not become one composite name.
        if word[0] in punctuation:
            tokens.append("")
        tokens.append(word.strip(punctuation))
        if word[-1] in punctuation:
            tokens.append("")
    for i, first in enumerate(tokens):
        if first not in by_first:
            continue
        length = max(_matched_length(stored, tokens, i) for stored in by_first[first])
        if length > 1:
            found[first].add(" ".join(tokens[i : i + length]))
    return found


def cohort(cur, owner, first_names):
    """Read all matching first names and aliases, independently of fuzzy search limits."""
    if not first_names:
        return []
    cur.execute(
        """
        SELECT contact_id,display_name,aliases FROM contacts
        WHERE owner_email=%s AND (
          unaccent(lower(split_part(btrim(regexp_replace(display_name, '[[:space:]]+', ' ', 'g')),' ',1)))=ANY(%s)
          OR EXISTS(SELECT FROM unnest(aliases) a
                    WHERE unaccent(lower(split_part(btrim(regexp_replace(a, '[[:space:]]+', ' ', 'g')),' ',1)))=ANY(%s))
        ) ORDER BY contact_id LIMIT 501
    """,
        (owner, sorted(first_names), sorted(first_names)),
    )
    rows = cur.fetchall()
    return rows if len(rows) <= 500 else []


def resolve_target(cur, owner, target):
    return unique_target(cohort(cur, owner, normalized(target).split()[:1]), target)
