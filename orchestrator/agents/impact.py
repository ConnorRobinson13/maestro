"""Per-change impact classification and the governance zone vocabulary
(DESIGN.md §5).

This is the safety-critical, *deterministic* half of governance: no LLM, no
database, no engine, no I/O of any kind. Given a unified diff, the base source
it was drafted against, and the confidence of the diagnosis behind it, it
returns the zone floor that change may claim, the human-readable reasons, and
the machine-readable verdict tag saying whether it could be assessed at all.

It lives apart from `ModuleAgent` deliberately: the security floor must be
exercisable — and reviewable — without standing up an operator agent, an
adapter, a compute provider and a database. The regex tables it depends on live
here with it, so the whole rule set reads top-to-bottom in one file.

`effective_zone` is the single governance formula both the Apply gate and the
read surface use; `Zone` is the shared vocabulary they speak.
"""

from __future__ import annotations

import re
from typing import NamedTuple


# --------------------------------------------------------------------------- #
# Governance zones (reuse green/yellow/red, DESIGN.md §5)
# --------------------------------------------------------------------------- #
class Zone(str):
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"


class ZoneBasis(str):
    """What a reported zone was computed FROM.

    Both write verbs report a zone and they do not mean the same thing, which
    is exactly the kind of difference a `zone: str` field hides:

      * an APPLY enforces the EFFECTIVE zone — the stricter of the Module
        ceiling and the change's classified impact (`effective_zone`), because
        an LLM-drafted change has an impact worth classifying;
      * a ROLLBACK enforces the CEILING alone, deliberately. The content it
        writes is the previously authorised source, not a new change, so there
        is no per-change impact to classify and none is invented.

    Carrying the basis on the outcome makes that answerable by a caller
    holding one, rather than by a reader diffing the two verbs.
    """

    EFFECTIVE = "effective"
    CEILING = "ceiling"


# The zone a change carrying NO usable classification is treated as: YELLOW,
# meaning review-required. THE safety default, declared exactly once — every
# place an unclassified change can enter the system reads it from here: the
# `ProposalArtifact.impact` field default, the cold-restart reconstruction
# (`ProposalArtifact.from_row`, for a legacy/NULL `impact` column), and the
# unknown-zone fallback in `effective_zone` below. An unclassified change is
# never silently autonomous.
UNCLASSIFIED_ZONE = Zone.YELLOW

# Ordering of the zones, strictest-first. Used to take the STRICTER of two
# zones (the effective zone = min rank of Module ceiling vs per-change impact).
# red is the most restrictive (0), green the most permissive (2).
_ZONE_RANK: dict[str, int] = {Zone.RED: 0, Zone.YELLOW: 1, Zone.GREEN: 2}

# Inverse map: rank -> zone name.  Used by effective_zone so the reverse
# lookup is an O(1) dict read, not a loop.
_RANK_TO_ZONE: dict[int, str] = {0: Zone.RED, 1: Zone.YELLOW, 2: Zone.GREEN}


def effective_zone(ceiling: str | None, impact: str | None) -> str:
    """The zone the Apply gate enforces — the SINGLE governance formula (§5).

    = the STRICTER of (Module static ceiling, per-change dynamic impact): the
    min rank in {red:0, yellow:1, green:2}. The per-change assessment can only
    pull autonomy DOWN, never up. Unknown/legacy/missing zones fall back to
    `UNCLASSIFIED_ZONE` (safe). Module-level so the read surface
    (serialize.proposal_row's `effective_zone` field, U-15) reports exactly
    what the gate will do — never a second, drifting reimplementation.
    """
    ceiling_rank = _ZONE_RANK.get(ceiling or "", _ZONE_RANK[UNCLASSIFIED_ZONE])
    impact_rank = _ZONE_RANK.get(impact or "", _ZONE_RANK[UNCLASSIFIED_ZONE])
    return _RANK_TO_ZONE[min(ceiling_rank, impact_rank)]


# Confidence thresholds (module-level constants, DESIGN.md §5). The impact
# classifier treats a low-confidence diagnosis as inherently unsafe (red) and a
# mid-confidence one as needing review (yellow); only a high-confidence,
# provably body-only change can reach green.
CONFIDENCE_HIGH = 0.8
CONFIDENCE_LOW = 0.4

# --------------------------------------------------------------------------- #
# Assessability (STEP 1) — the verdict tag, and the prose that explains it
# --------------------------------------------------------------------------- #
# STEP 1 returns RED for a change the classifier could not look at at all: the
# engine gave us no source, or the drafted diff is empty. That is a DIFFERENT
# fact from the RED the risk rails return, which means "I looked, and this is
# dangerous". Both block identically — the zone math does not care — but the
# read surface must be able to tell an operator which one they are looking at
# (#144), and `is_unassessable` is the one discriminator.


class ImpactVerdict(str):
    """WHICH KIND of verdict a classification is — the machine-readable half.

    A zone says how dangerous a change is; this says whether the classifier
    managed to look at it at all:

      ``assessed``      the classifier read the change and graded it. Any zone.
                        A red ASSESSED verdict means "I looked, and this is
                        dangerous".
      ``unassessable``  the classifier could not read the change at all — no
                        source to diff against, or an empty/unparseable diff.
                        Always red; the fail-safe firing, not a finding.

    Persisted on the proposal as `proposals.impact_verdict` (migration 013) and
    read back by `is_unassessable`. It exists so the discriminator is a tag and
    not the operator-facing prose below: #144 matched the reason STRINGS, which
    meant rewording a sentence silently reclassified every historical row that
    carried the old wording (#166). NULL/unknown on a row means "no tag
    recorded" and is never claimed as unassessable.
    """

    ASSESSED = "assessed"
    UNASSESSABLE = "unassessable"


# The operator-facing prose for the two STEP 1 outcomes. PRESENTATIONAL: named
# constants so the wording has one home and the tests can assert it, but
# nothing branches on them — reword freely, the verdict tag carries the meaning.
UNASSESSABLE_NO_SOURCE = "no source to diff against — change cannot be assessed"
UNASSESSABLE_EMPTY_DIFF = "empty or unparseable diff — change cannot be assessed"


class ImpactAssessment(NamedTuple):
    """One classification: the zone, why, and which kind of verdict it is.

    Named rather than a bare 3-tuple so the third element reads as a verdict
    at every call site. Note it is a WIDENING: the two-element unpack #144's
    callers used (``zone, reasons = classify_impact(...)``) now raises, which
    is the point — a caller that ignores the verdict is a caller that would
    have gone back to guessing it from `reasons`.
    """

    zone: str
    reasons: list[str]
    verdict: str


def is_unassessable(impact: str | None, verdict: str | None) -> bool:
    """True when a RED verdict came from STEP 1 (assessability), not risk.

    Takes BOTH halves of the verdict: an unassessable proposal is red *because*
    nothing could be assessed, so a non-red impact carrying the unassessable
    tag (a hand-edited row, a future reclassification) is incoherent and
    reported as the ordinary verdict it claims to be, never as a block.
    Legacy/NULL tags — pre-migration-013 rows the backfill could not classify,
    or anything unrecognised — are likewise never claimed as unassessable: an
    unknown verdict stays the plain red it was, not softened.

    PRESENTATION ONLY. Nothing here feeds `effective_zone` or the Apply gate:
    an unassessable change blocks exactly as it did before.
    """
    return impact == Zone.RED and verdict == ImpactVerdict.UNASSESSABLE

# Maximum added lines for a GREEN classification. A large addition is a
# near-total rewrite via additions — structurally drastic even if no line is
# individually flagged.  Larger edits are YELLOW (not red: they don't carry an
# inherent security signal, they just exceed what we can confidently call
# "minimal").
GREEN_MAX_ADDED_LINES = 20

# --------------------------------------------------------------------------- #
# Pattern sets for classify_impact (safety-critical, biased toward caution)
# --------------------------------------------------------------------------- #

# SECRET_PATTERNS — credential / permission / infra signals.
# If ANY of these match an added or removed diff line we force RED. A false RED
# costs a human review; a false GREEN could leak a credential or escalate
# privilege. Kept deliberately broad. Matching is case-insensitive.
_SECRET_PATTERNS: list[re.Pattern] = [
    # generic secrets
    re.compile(r"secret", re.IGNORECASE),
    re.compile(r"password", re.IGNORECASE),
    re.compile(r"passwd", re.IGNORECASE),
    # token: loosen \btoken\b so accessToken / refreshToken / tokens all match
    re.compile(r"[_a-z]?token", re.IGNORECASE),
    re.compile(r"api[_-]?key", re.IGNORECASE),
    re.compile(r"creds?", re.IGNORECASE),           # credential / cred / creds
    re.compile(r"credential", re.IGNORECASE),
    re.compile(r"\bauth\b", re.IGNORECASE),
    re.compile(r"bearer", re.IGNORECASE),
    re.compile(r"access[_-]?key", re.IGNORECASE),
    re.compile(r"private[_-]?key", re.IGNORECASE),
    re.compile(r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY"),
    # key-file extensions
    re.compile(r"\.pem\b", re.IGNORECASE),
    re.compile(r"\.key\b", re.IGNORECASE),
    # SSH / cloud provider signals
    re.compile(r"\bssh\b", re.IGNORECASE),
    re.compile(r"id_rsa", re.IGNORECASE),
    re.compile(r"aws_", re.IGNORECASE),
    re.compile(r"\bgcp\b", re.IGNORECASE),
    re.compile(r"\bazure\b", re.IGNORECASE),
    re.compile(r"base64", re.IGNORECASE),
    # permission / IAM / infra
    re.compile(r"\bpermission", re.IGNORECASE),
    re.compile(r"\bgrant\b", re.IGNORECASE),
    re.compile(r"\brole[_-]?arn\b", re.IGNORECASE),
    re.compile(r"\biam\b", re.IGNORECASE),
    re.compile(r"\bsudo\b", re.IGNORECASE),
    re.compile(r"\bchmod\b", re.IGNORECASE),
    re.compile(r"\bchown\b", re.IGNORECASE),
]

# DANGER_PATTERNS — network egress, dynamic execution, env/filesystem access.
# These patterns catch code that can exfiltrate data or run arbitrary commands
# even without touching a "secret" variable. They are RED regardless of context.
# Kept separate from _SECRET_PATTERNS so each class of risk is self-documenting.
_DANGER_PATTERNS: list[re.Pattern] = [
    # --- network egress -------------------------------------------------------
    # HTTP client libraries used directly in code
    re.compile(r"\brequests\b", re.IGNORECASE),
    re.compile(r"\bhttpx\b", re.IGNORECASE),
    re.compile(r"\burllib\b", re.IGNORECASE),
    re.compile(r"\burlopen\b", re.IGNORECASE),
    re.compile(r"\baiohttp\b", re.IGNORECASE),
    re.compile(r"\bsocket\b", re.IGNORECASE),
    # other egress channels (mail/ftp/dns/ssh-client) — also surface as new
    # call-identifiers, but flagged here as explicit egress for completeness.
    re.compile(r"\bsmtplib\b", re.IGNORECASE),
    re.compile(r"\bftplib\b", re.IGNORECASE),
    re.compile(r"\bparamiko\b", re.IGNORECASE),
    re.compile(r"\bdnspython\b", re.IGNORECASE),
    # shell network tools
    re.compile(r"\bcurl\b", re.IGNORECASE),
    re.compile(r"\bwget\b", re.IGNORECASE),
    # URL literals — an attacker can embed an exfil URL in what looks like a
    # comment or string literal; flag both schemes.
    re.compile(r"https?://", re.IGNORECASE),
    # --- dynamic exec / process -----------------------------------------------
    re.compile(r"\beval\s*\("),
    re.compile(r"\bexec\s*\("),
    re.compile(r"\bcompile\s*\("),
    re.compile(r"\b__import__\b"),
    re.compile(r"\bimportlib\b", re.IGNORECASE),
    re.compile(r"\bsubprocess\b", re.IGNORECASE),
    re.compile(r"\bos\.system\b"),
    re.compile(r"\bos\.popen\b"),
    re.compile(r"\bpty\.spawn\b"),
    # --- env / filesystem-sensitive -------------------------------------------
    re.compile(r"\bos\.environ\b"),
    re.compile(r"\bgetenv\b"),
    re.compile(r"environ\["),
    # sensitive filesystem paths
    re.compile(r"/etc/"),
    re.compile(r"~/\.ssh"),
    re.compile(r"\.pem\b", re.IGNORECASE),   # also caught by secrets; belt+suspenders
    re.compile(r"\.key\b", re.IGNORECASE),
    re.compile(r"\bid_rsa\b", re.IGNORECASE),
]

# SIGNATURE_RE — def/class header or decorator line. If a changed (+/-) diff
# line is a signature or decorator, callers may break -> at least YELLOW.
# Best-effort multi-line/decorator detection:
#   • async def / def / class header lines
#   • decorator lines (@...) — a decorator change alters the effective function
#     signature (added/removed memoize, auth required, etc.)
#   • a line that starts with whitespace then ")" is likely a parameter-
#     continuation line in a multi-line signature; also flagged.
_SIGNATURE_RE = re.compile(
    r"^[ \t]*(?:"
    r"(?:async[ \t]+)?(?:def|class)[ \t]+"   # def/class header
    r"|@\w"                                    # decorator (@something)
    r"|(?:\w.*,\s*$)"                          # param continuation ending with comma
    r"|\)[ \t]*(?:->|:)"                       # closing paren of multi-line sig
    r")"
)

# IMPORT_RE — import or from-import line. Adding/changing a dependency is at
# least YELLOW (new dep, new version, possible supply-chain surface).
_IMPORT_RE = re.compile(r"^[ \t]*(?:import|from)[ \t]+")

# CALL_IDENTIFIER_RE — extract "call identifiers" of the form `name(` or
# `obj.method(` from source text.  Used for the "no new call-identifiers" GREEN
# gate: if an added line introduces a call not already present in the original
# source, we downgrade to YELLOW.  This is a coarse guard against
# "reuse-an-already-imported-dangerous-symbol" evasions (e.g., `requests` was
# imported before; the diff only adds a call-site, so _DANGER_PATTERNS won't
# fire on the import line — but a new call to `requests.post(` is still risky).
# Limitation: captures syntactic call-sites only; does not track symbol aliases
# (import x as y; y()) or dynamic dispatch. Good enough for a diff heuristic.
_CALL_ID_RE = re.compile(r"([\w.]+)\s*\(")


def classify_impact(  # noqa: C901 — long but intentionally exhaustive; each guard is a safety rail
    *,
    diff: str,
    base_content: str | None,
    confidence: float,
) -> ImpactAssessment:
    """Deterministic per-change impact classifier (NO LLM, NO dep-graph).

    Takes exactly what it reads: the drafted `diff`, the `base_content` it was
    drafted against (None when the engine has no readable source), and the
    `confidence` of the diagnosis behind it.

    Returns an `ImpactAssessment` — (zone, reasons, verdict) — with zone in
    {green, yellow, red} and `verdict` the machine-readable `ImpactVerdict`
    STEP 1 decided: `unassessable` when there was nothing to look at,
    `assessed` on every path that got past it. This is the safety-critical
    surface — rules are explicit and biased toward caution. Anything not
    PROVABLY a safe, isolated, backward-compatible body-only change defaults
    to YELLOW. Any danger/secret/delete/low-confidence signal forces RED.

    Waterfall (short-circuits at first RED hit):
      1. Assessability (empty diff / no source) -> RED
      2. Danger patterns (network, exec, env) -> RED
      3. Secret/credential/permission patterns -> RED
      4. Signature delete/rename -> RED
      5. Deletion ratio > 50% -> RED
      6. Low confidence -> RED
      7. Signature changed / import changed / mid-confidence -> YELLOW
      8. New call-identifiers not in original source -> YELLOW
      9. Added-line count > GREEN_MAX_ADDED_LINES -> YELLOW
     10. Addition churn (added > 50% of base lines) -> YELLOW
     11. All clear -> GREEN

    Residual risk we accept at GREEN: without a dependency graph we cannot
    prove nothing downstream consumes this runnable. The Module static
    ceiling (its `apply_zone`) is the backstop.
    """
    reasons: list[str] = []

    # ------------------------------------------------------------------ #
    # STEP 1: assessability — cannot reason about the change at all.
    # ------------------------------------------------------------------ #
    if base_content is None:
        reasons.append(UNASSESSABLE_NO_SOURCE)
        return ImpactAssessment(Zone.RED, reasons, ImpactVerdict.UNASSESSABLE)
    if not diff.strip():
        reasons.append(UNASSESSABLE_EMPTY_DIFF)
        return ImpactAssessment(Zone.RED, reasons, ImpactVerdict.UNASSESSABLE)

    # Split the diff into changed content lines only. Skip unified-diff
    # headers (---/+++) and hunk markers (@@). Strip the leading +/- sigil.
    added: list[str] = []
    removed: list[str] = []
    for line in diff.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("@@"):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])

    changed = [*added, *removed]

    # ------------------------------------------------------------------ #
    # STEP 2: danger patterns — network egress, dynamic exec, env/fs.
    # Scan added AND removed lines; even removing an egress call is relevant
    # (indicates the symbol is in scope). Kept separate from secret patterns
    # so each class of risk is self-documenting.
    # ------------------------------------------------------------------ #
    danger_hits = sorted({
        pat.pattern
        for pat in _DANGER_PATTERNS
        for line in changed
        if pat.search(line)
    })
    if danger_hits:
        reasons.append(
            "introduces network egress, dynamic exec, or sensitive env/fs access"
        )
        return ImpactAssessment(Zone.RED, reasons, ImpactVerdict.ASSESSED)

    # ------------------------------------------------------------------ #
    # STEP 3: secret / credential / permission / infra signals.
    # ------------------------------------------------------------------ #
    secret_hits = sorted({
        pat.pattern
        for pat in _SECRET_PATTERNS
        for line in changed
        if pat.search(line)
    })
    if secret_hits:
        reasons.append("touches secrets/credentials/permissions/infra")
        return ImpactAssessment(Zone.RED, reasons, ImpactVerdict.ASSESSED)

    # ------------------------------------------------------------------ #
    # STEP 4: function/class DELETED or RENAMED.
    # A removed signature line not re-added identically -> RED. Callers
    # that reference the old name break hard.
    # ------------------------------------------------------------------ #
    added_set = set(added)
    removed_signatures = [ln for ln in removed if _SIGNATURE_RE.match(ln)]
    deleted_or_renamed = [ln for ln in removed_signatures if ln not in added_set]
    if deleted_or_renamed:
        reasons.append("deletes or renames a function/class/decorator")
        return ImpactAssessment(Zone.RED, reasons, ImpactVerdict.ASSESSED)

    # ------------------------------------------------------------------ #
    # STEP 5: large deletion ratio (> 50% of base lines removed).
    # ------------------------------------------------------------------ #
    base_lines = base_content.splitlines()
    if base_lines and (len(removed) / len(base_lines)) > 0.5:
        reasons.append("large deletion ratio (>50% of lines removed)")
        return ImpactAssessment(Zone.RED, reasons, ImpactVerdict.ASSESSED)

    # ------------------------------------------------------------------ #
    # STEP 6: low-confidence diagnosis. A fix we don't trust is never
    # autonomous, regardless of the diff content.
    # ------------------------------------------------------------------ #
    if confidence < CONFIDENCE_LOW:
        reasons.append(f"low diagnosis confidence (<{CONFIDENCE_LOW})")
        return ImpactAssessment(Zone.RED, reasons, ImpactVerdict.ASSESSED)

    # ------------------------------------------------------------------ #
    # STEPS 7-10: evaluate YELLOW signals (accumulate, don't short-circuit)
    # ------------------------------------------------------------------ #

    # STEP 7a: a signature line changed (added a def/class/decorator header
    # or a removed one was re-added in altered form). Callers may break
    # even without a delete/rename (changed params, added decorator, etc.).
    # Best-effort; also catches parameter-continuation lines and decorator
    # changes — see _SIGNATURE_RE comment.
    added_signatures = [ln for ln in added if _SIGNATURE_RE.match(ln)]
    signature_changed = bool(added_signatures) or bool(removed_signatures)
    if signature_changed:
        reasons.append("a function/method/class signature or decorator changed")

    # STEP 7b: import / dependency lines added or changed.
    import_changed = any(_IMPORT_RE.match(ln) for ln in changed)
    if import_changed:
        reasons.append("import/dependency lines added or changed")

    # STEP 7c: mid-band confidence.
    mid_confidence = CONFIDENCE_LOW <= confidence < CONFIDENCE_HIGH
    if mid_confidence:
        reasons.append(
            f"diagnosis confidence below the green bar ({CONFIDENCE_HIGH})"
        )

    # STEP 8: "no new call-identifiers" GREEN gate.
    # Extract call-site identifiers from ADDED lines and from the ORIGINAL
    # source. If an added line introduces a call identifier (e.g.
    # `requests.post(`, `open(`, `os.system(`) that is NOT already present
    # in the original source, downgrade to YELLOW. This coarsely closes the
    # "reuse an already-imported dangerous symbol" evasion: danger-pattern
    # checks fire on the import change; this gate fires if the import was
    # already there and the diff only adds a new call-site.
    # Limitation: does not track aliased imports or dynamic dispatch.
    original_calls = set(_CALL_ID_RE.findall(base_content))
    new_call_ids: list[str] = []
    for ln in added:
        for call_id in _CALL_ID_RE.findall(ln):
            if call_id not in original_calls:
                new_call_ids.append(call_id)
    new_call_ids = sorted(set(new_call_ids))
    new_callers = bool(new_call_ids)
    if new_callers:
        reasons.append(
            f"introduces call-site(s) not present in original source: "
            f"{', '.join(new_call_ids[:5])}"
        )

    # STEP 9: absolute added-line count cap for GREEN.
    # A large addition is a near-total rewrite via additions — too large
    # to confidently call "minimal". Downgrade to YELLOW (not RED: no
    # inherent security signal, just size).
    too_many_added = len(added) > GREEN_MAX_ADDED_LINES
    if too_many_added:
        reasons.append(
            f"added-line count ({len(added)}) exceeds GREEN_MAX_ADDED_LINES "
            f"({GREEN_MAX_ADDED_LINES})"
        )

    # STEP 10: addition churn rail (parallel to deletion ratio check).
    # If more than 50% of the base lines are NEW additions the change is a
    # near-total rewrite via additions — structurally drastic even if no
    # individual line is flagged. YELLOW (not red: no security signal).
    too_many_churn = bool(base_lines and (len(added) / len(base_lines)) > 0.5)
    if too_many_churn:
        reasons.append("addition churn >50% of base lines — near-total rewrite")

    # ------------------------------------------------------------------ #
    # STEP 11: GREEN gate — ALL of the above YELLOW signals must be clear.
    # Anything not PROVABLY green is YELLOW.
    # ------------------------------------------------------------------ #
    if not any([
        signature_changed, import_changed, mid_confidence,
        new_callers, too_many_added, too_many_churn,
    ]):
        reasons.append("body-only, backward-compatible, high-confidence change")
        return ImpactAssessment(Zone.GREEN, reasons, ImpactVerdict.ASSESSED)

    return ImpactAssessment(Zone.YELLOW, reasons, ImpactVerdict.ASSESSED)
