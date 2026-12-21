import ipaddress
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from app.developer.errors import ValidationError

ALLOWED_GITHUB_REPO_HOSTS = frozenset({"github.com"})
ALLOWED_GITHUB_FETCH_HOSTS = frozenset({"api.github.com", "codeload.github.com", "github.com"})
_GITHUB_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_GITHUB_URL_IN_TEXT_RE = re.compile(r"https?://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", re.IGNORECASE)
_REF_RE = re.compile(r"^[A-Za-z0-9._/\-]{1,200}$")


@dataclass(frozen=True)
class CanonicalGitHubRepo:
    owner: str
    name: str
    canonical_url: str


def _reject_ip_or_unsafe_host(host: str) -> None:
    clean = host.strip().lower().rstrip(".")
    if not clean:
        raise ValidationError("URL host cannot be empty.")
    try:
        ipaddress.ip_address(clean.strip("[]"))
        raise ValidationError("IP-literal hosts are not permitted.")
    except ValueError:
        pass
    if clean in {"localhost", "metadata.google.internal"} or clean.endswith(".local"):
        raise ValidationError(f"Unsafe host rejected: {clean}")


def parse_canonical_github_url(raw_url: str) -> CanonicalGitHubRepo:
    """
    Validates and normalizes a public GitHub repository URL to:
      https://github.com/<owner>/<repo>
    Rejects credentials, non-HTTPS schemes, unexpected ports, queries, fragments,
    IP literals, traversal segments, and non-GitHub hosts.
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValidationError("Repository URL must be a non-empty string.")

    text = raw_url.strip()
    if any(ch.isspace() for ch in text) or "\0" in text:
        raise ValidationError("Repository URL contains invalid whitespace or null bytes.")

    parsed = urlparse(text)
    if parsed.scheme.lower() != "https":
        raise ValidationError("Only HTTPS GitHub repository URLs are supported.")
    if parsed.username or parsed.password:
        raise ValidationError("URL credentials are not allowed.")
    if parsed.port is not None and parsed.port != 443:
        raise ValidationError("Non-standard ports are not allowed.")
    if parsed.query or parsed.fragment or parsed.params:
        raise ValidationError("Query parameters and fragments are not allowed in repository URLs.")

    host = (parsed.hostname or "").lower()
    _reject_ip_or_unsafe_host(host)
    if host not in ALLOWED_GITHUB_REPO_HOSTS:
        raise ValidationError("Only public https://github.com/<owner>/<repo> URLs are supported.")

    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) != 2:
        raise ValidationError("Repository URL must match https://github.com/<owner>/<repo>.")

    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]

    if owner in {".", ".."} or repo in {".", ".."}:
        raise ValidationError("Invalid repository path segments.")
    if not _GITHUB_SEGMENT_RE.match(owner) or not _GITHUB_SEGMENT_RE.match(repo):
        raise ValidationError("Invalid GitHub owner or repository name.")

    return CanonicalGitHubRepo(
        owner=owner,
        name=repo,
        canonical_url=f"https://github.com/{owner}/{repo}",
    )


def validate_git_ref(ref: Optional[str]) -> Optional[str]:
    if ref is None:
        return None
    cleaned = ref.strip()
    if not cleaned:
        return None
    if ".." in cleaned or cleaned.startswith("/") or cleaned.startswith("-") or "\0" in cleaned:
        raise ValidationError("Invalid branch or ref name.")
    if not _REF_RE.match(cleaned):
        raise ValidationError("Branch or ref contains unsupported characters.")
    return cleaned


def validate_github_redirect_url(url: str) -> str:
    """
    Validates HTTP redirect Location targets during GitHub API/tarball fetches.
    Prevents SSRF to arbitrary hosts, Azure IMDS, private IPs, or non-HTTPS URLs.
    """
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValidationError("Blocked redirect to non-HTTPS destination.")
    if parsed.username or parsed.password:
        raise ValidationError("Blocked redirect containing credentials.")
    if parsed.port is not None and parsed.port != 443:
        raise ValidationError("Blocked redirect to unexpected port.")
    host = (parsed.hostname or "").lower()
    _reject_ip_or_unsafe_host(host)
    if host not in ALLOWED_GITHUB_FETCH_HOSTS:
        raise ValidationError(f"Blocked redirect to unapproved host: {host}")
    return url.strip()


def extract_github_url_from_prompt(prompt: str) -> Optional[str]:
    """Detects a GitHub repository URL inside a prompt for actionable guidance (never auto-imports)."""
    if not prompt:
        return None
    match = _GITHUB_URL_IN_TEXT_RE.search(prompt)
    if not match:
        return None
    candidate = match.group(0).rstrip(".,;:)!?\"'")
    try:
        return parse_canonical_github_url(candidate).canonical_url
    except ValidationError:
        return None
