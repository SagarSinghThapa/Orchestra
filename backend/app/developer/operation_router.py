import re
from typing import Optional

from app.developer.errors import ValidationError
from app.developer.schemas import TaskType

_TEST_GEN_RE = re.compile(
    r"\b(generate|write|create|add)\s+(unit\s+|integration\s+|pytest\s+)?tests?\b|\btest\s+cases?\b",
    re.IGNORECASE,
)
_DOC_GEN_RE = re.compile(
    r"\b(?:generate|write|create|update|build)\s+(?:a\s+|the\s+)?(?:docs?|documentation|readme)\b"
    r"|\bdocument\s+(?:this|the)\s+(?:module|file|codebase|repository|repo|api|function|class|project)\b"
    r"|\bapi\s+documentation\b",
    re.IGNORECASE,
)
_CODE_GEN_RE = re.compile(
    r"\b(generate|implement|create|write|refactor|add|patch)\s+(a\s+|an\s+|the\s+)?(python|fastapi|endpoint|function|class|script|code|module|component|patch)\b",
    re.IGNORECASE,
)
_BUG_INVESTIGATION_RE = re.compile(
    r"\b(?:find|identify|detect|check\s+for|list|investigate|uncover|diagnose)\s+(?:potential\s+)?(?:bugs?|defects?|issues?|flaws?|vulnerabilities|race\s+conditions?)\b"
    r"|\b(bug\s+investigation|debug|root\s+cause)\b",
    re.IGNORECASE,
)
_CODE_REVIEW_RE = re.compile(
    r"\b(code\s+review|review\s+(the\s+)?(code|auth|authentication|implementation|security|pr|module))\b",
    re.IGNORECASE,
)
_ARCH_ANALYSIS_RE = re.compile(
    r"\b(architecture|architectural|execution\s+flow|entry\s+points?|system\s+design|directory\s+structure|dependency\s+relationships)\b",
    re.IGNORECASE,
)
_CODE_EXPLANATION_RE = re.compile(
    r"\b(explain|how\s+does|walk\s+through|trace\s+(?:the\s+|its\s+)?(?:execution|entry\s+point)|interact|pipeline)\b",
    re.IGNORECASE,
)
_REPO_ANALYSIS_RE = re.compile(
    r"\b(analyze|inspect|summarize|overview|audit)\b.*\b(repo|repository|codebase|project)\b|\brepo_analysis\b",
    re.IGNORECASE,
)


def classify_developer_operation(
    prompt: str,
    explicit_task_type: Optional[str | TaskType] = None,
    has_target_files: bool = False,
) -> TaskType:
    """
    Shared deterministic developer operation classifier used by BOTH synchronous
    and SSE orchestrator paths.
    - Strictly validates explicit_task_type (never silently coerces invalid values to CODE_GEN).
    - Uses intent-aware precedence: explicit test/doc gen -> bug investigation -> code review
      -> repo analysis -> architecture analysis -> code explanation -> code gen.
    - Ambiguous requests default safely to read-only REPO_ANALYSIS.
    """
    if explicit_task_type is not None:
        if isinstance(explicit_task_type, TaskType):
            return explicit_task_type
        if isinstance(explicit_task_type, str):
            cleaned = explicit_task_type.strip()
            if cleaned:
                try:
                    return TaskType(cleaned)
                except ValueError as exc:
                    raise ValidationError(
                        f"Unsupported developer operation '{cleaned}'. "
                        f"Valid operations: {[t.value for t in TaskType]}"
                    ) from exc

    text = (prompt or "").strip()

    if _TEST_GEN_RE.search(text):
        return TaskType.TEST_GENERATION
    if _DOC_GEN_RE.search(text):
        return TaskType.DOC_GEN
    if _BUG_INVESTIGATION_RE.search(text):
        return TaskType.BUG_INVESTIGATION
    if _CODE_REVIEW_RE.search(text):
        return TaskType.CODE_REVIEW
    if _REPO_ANALYSIS_RE.search(text):
        return TaskType.REPO_ANALYSIS
    if _ARCH_ANALYSIS_RE.search(text):
        return TaskType.ARCHITECTURE_ANALYSIS
    if _CODE_EXPLANATION_RE.search(text):
        return TaskType.CODE_EXPLANATION
    if _CODE_GEN_RE.search(text) or has_target_files:
        return TaskType.CODE_GEN

    return TaskType.REPO_ANALYSIS
