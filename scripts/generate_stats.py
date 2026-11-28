#!/usr/bin/env python3
"""Generate the "GitHub at a glance" card: total commits and total repositories.

Outputs assets/stats/summary.svg (dark), assets/stats/summary-light.svg (light) and STATS.md.
Standard library only. Set GITHUB_TOKEN to raise the API rate limit (automatic in GitHub Actions).
On any error the script exits without touching the existing files.

Definitions
  - Total commits: all-time commits authored by the account. With a personal token (secret PROFILE_TOKEN),
    every branch of every repository the account can access is scanned (own, collaborator, organisation,
    private, forks) and commits are de-duplicated by SHA. Public commit search is added to that set.
    The GitHub contributions total is used instead when it is higher (e.g. access since removed).
  - Total repositories: repositories owned by the account, forks excluded. Public and private with a
    personal token, public only otherwise. Private repository names are never published.
"""
import datetime as dt
import html
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

USER = os.environ.get("GH_USER", "keitaflora01")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "assets", "stats")
HAS_PROFILE_TOKEN = False  # set by detect_personal_token()
FONT = "'Segoe UI',-apple-system,BlinkMacSystemFont,'Helvetica Neue',Arial,sans-serif"

THEMES = {
    "dark": dict(bg0="#0B2348", bg1="#173D70", ink="#FFFFFF", muted="#9FB3CF", accent="#8FD3B0",
                 tile="#FFFFFF", icon_bg="#278653", icon="#FFFFFF", border=None),
    "light": dict(bg0="#FFFFFF", bg1="#EEF5F1", ink="#0B2348", muted="#5A6B85", accent="#1F7A4A",
                  tile="#0B2348", icon_bg="#278653", icon="#FFFFFF", border="#D6E0EA"),
}


def api(path):
    req = urllib.request.Request("https://api.github.com" + path,
                                 headers={"User-Agent": "profile-stats-generator", "Accept": "application/vnd.github+json"})
    if os.environ.get("GITHUB_TOKEN"):
        req.add_header("Authorization", f"Bearer {os.environ['GITHUB_TOKEN']}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def detect_personal_token():
    """True if the token is the account's own classic token with the `repo` scope.

    No token or the default Actions token: False. A personal token that cannot read private
    repositories is an error, so that incomplete figures are never presented as complete.
    """
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return False
    req = urllib.request.Request("https://api.github.com/user", headers={
        "User-Agent": "profile-stats-generator", "Authorization": f"Bearer {token.strip()}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            login = json.loads(r.read().decode("utf-8"))["login"]
            scopes = {s.strip() for s in (r.headers.get("X-OAuth-Scopes") or "").split(",") if s.strip()}
    except urllib.error.HTTPError as e:
        if e.code == 403:  # the default Actions token cannot call /user
            return False
        raise
    if login.lower() != USER.lower():
        raise RuntimeError("PROFILE_TOKEN belongs to another account")
    if "repo" not in scopes:
        raise RuntimeError("PROFILE_TOKEN must be a classic token with the 'repo' scope")
    print(f"Personal token OK, scopes: {', '.join(sorted(scopes))}")
    return True


def count_owned_repos():
    """(public, private) repositories owned by the token's account, forks excluded."""
    owned = [r for r in paginate("/user/repos?affiliation=owner&visibility=all") if not r["fork"]]
    private = sum(1 for r in owned if r["private"])
    return len(owned) - private, private


def get_repos():
    repos, page = [], 1
    while True:
        batch = api(f"/users/{USER}/repos?type=owner&per_page=100&page={page}")
        repos += batch
        if len(batch) < 100:
            return [r for r in repos if not r["fork"]]
        page += 1


def graphql(query, variables):
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("GITHUB_TOKEN is required for the GraphQL API")
    body = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request("https://api.github.com/graphql", data=body, headers={
        "User-Agent": "profile-stats-generator", "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8"))
    if data.get("errors"):
        raise RuntimeError(data["errors"])
    return data["data"]


def get_commit_total():
    """All-time commits counted by GitHub as contributions, in ANY repository (not only the user's own).

    Summed year by year since the account was created (GraphQL allows at most one year per query).
    With a personal token of the account (secret PROFILE_TOKEN), commits to private repositories are included too.
    """
    created = graphql("query($l:String!){user(login:$l){createdAt}}", {"l": USER})["user"]["createdAt"]
    start = dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
    now = dt.datetime.now(dt.timezone.utc)
    q = ("query($l:String!,$f:DateTime!,$t:DateTime!){user(login:$l){"
         "contributionsCollection(from:$f,to:$t){totalCommitContributions}}}")
    total = 0
    while start < now:
        end = min(start + dt.timedelta(days=365), now)
        total += graphql(q, {"l": USER, "f": start.isoformat(), "t": end.isoformat()})[
            "user"]["contributionsCollection"]["totalCommitContributions"]
        start = end
    return total, created[:10]


def paginate(path):
    page, sep = 1, "&" if "?" in path else "?"
    while True:
        batch = api(f"{path}{sep}per_page=100&page={page}")
        yield from batch
        if len(batch) < 100:
            return
        page += 1


def scan_accessible_repos():
    """SHAs of the user's commits on every branch of every repository the personal token can access.

    Never print repository or branch names here: the Actions logs of a public repository are public.
    """
    shas, skipped, scanned_private, scanned = set(), 0, 0, 0
    for repo in paginate("/user/repos?affiliation=owner,collaborator,organization_member"):
        base = f"/repos/{repo['full_name']}"
        scanned += 1
        scanned_private += bool(repo.get("private"))
        try:
            for branch in paginate(f"{base}/branches"):
                query = urllib.parse.urlencode({"sha": branch["commit"]["sha"], "author": USER})
                shas.update(c["sha"] for c in paginate(f"{base}/commits?{query}"))
        except urllib.error.HTTPError as e:
            # 409 = empty repository, 404/451 = unavailable. Anything else (rate limit, SSO...) must not go unnoticed.
            if e.code not in (404, 409, 451):
                raise RuntimeError(f"HTTP {e.code} while scanning a repository") from None
            skipped += 1
    print(f"Accessible repositories: {scanned}, including {scanned_private} private")
    print(f"Scan done: {len(shas)} unique commits, {skipped} repositories empty or unavailable")
    return shas


def search_public_commits():
    """SHAs found by public commit search (first 1000 results at most, GitHub's limit)."""
    shas = set()
    for page in range(1, 11):
        items = api(f"/search/commits?q=author:{USER}&per_page=100&page={page}")["items"]
        shas.update(c["sha"] for c in items)
        if len(items) < 100:
            break
    return shas


# Simple 24x24 glyphs drawn in the icon colour
COMMIT_ICON = ('<line x1="2" y1="12" x2="7.5" y2="12" stroke="{c}" stroke-width="2.4" stroke-linecap="round"/>'
               '<line x1="16.5" y1="12" x2="22" y2="12" stroke="{c}" stroke-width="2.4" stroke-linecap="round"/>'
               '<circle cx="12" cy="12" r="4.5" fill="none" stroke="{c}" stroke-width="2.4"/>')
REPO_ICON = ('<path d="M5 4.5A2.5 2.5 0 0 1 7.5 2H19v16H7.5A2.5 2.5 0 0 0 5 20.5z" fill="none" stroke="{c}" stroke-width="2.2" stroke-linejoin="round"/>'
             '<path d="M5 20.5A2.5 2.5 0 0 0 7.5 23H19v-5" fill="none" stroke="{c}" stroke-width="2.2" stroke-linejoin="round"/>'
             '<line x1="9" y1="7" x2="15" y2="7" stroke="{c}" stroke-width="2" stroke-linecap="round"/>')


def tile(x, y, w, h, t, icon, value, label, note):
    return (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="16" fill="{t["tile"]}" fill-opacity=".05" stroke="{t["tile"]}" stroke-opacity=".12"/>'
            f'<rect x="{x+28}" y="{y+(h-64)/2}" width="64" height="64" rx="16" fill="{t["icon_bg"]}"/>'
            f'<g transform="translate({x+28+14},{y+(h-64)/2+14}) scale(1.5)">{icon.format(c=t["icon"])}</g>'
            f'<text x="{x+118}" y="{y+h/2+6}" font-size="50" font-weight="800" fill="{t["ink"]}">{value:,}</text>'
            f'<text x="{x+118}" y="{y+h/2+34}" font-size="15" font-weight="600" fill="{t["ink"]}">{html.escape(label)}</text>'
            f'<text x="{x+w-24}" y="{y+30}" text-anchor="end" font-size="12" fill="{t["muted"]}">{html.escape(note)}</text>')


def summary_svg(commits, repos, asof, t, since):
    w, h = 1000, 250
    tw, th, ty = (w - 72 - 24) / 2, 150, 72
    border = f'<rect x=".5" y=".5" width="{w-1}" height="{h-1}" rx="16" fill="none" stroke="{t["border"]}"/>' if t["border"] else ""
    label = f"As of {asof}: {commits} total commits since {since} and {repos} repositories (forks excluded)."
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="{html.escape(label)}">
<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{t["bg0"]}"/><stop offset="1" stop-color="{t["bg1"]}"/></linearGradient>
<clipPath id="c"><rect width="{w}" height="{h}" rx="16"/></clipPath></defs>
<style>text{{font-family:{FONT}}}</style>
<g clip-path="url(#c)"><rect width="{w}" height="{h}" fill="url(#bg)"/><rect width="6" height="{h}" fill="#278653"/></g>
<text x="36" y="44" font-size="12" font-weight="700" letter-spacing="2" fill="{t["accent"]}">GITHUB AT A GLANCE</text>
<text x="{w-36}" y="44" text-anchor="end" font-size="12.5" fill="{t["muted"]}">As of {asof}</text>
{tile(36, ty, tw, th, t, COMMIT_ICON, commits, "Total commits", ("all repositories · since " if HAS_PROFILE_TOKEN else "public activity · since ") + dt.date.fromisoformat(since).strftime("%b %Y"))}
{tile(36 + tw + 24, ty, tw, th, t, REPO_ICON, repos, "Total repositories", ("public + private" if HAS_PROFILE_TOKEN else "public") + " · forks excluded")}
{border}
</svg>'''


def main():
    global HAS_PROFILE_TOKEN
    HAS_PROFILE_TOKEN = detect_personal_token()
    repos = get_repos()  # public only: the only names listed in STATS.md
    repo_total = len(repos)
    if HAS_PROFILE_TOKEN:
        public, private = count_owned_repos()
        repo_total = public + private
        print(f"Owned repositories: {public} public + {private} private")
    contributions, since = get_commit_total()
    shas = search_public_commits()
    if HAS_PROFILE_TOKEN:
        shas |= scan_accessible_repos()
    commits = max(contributions, len(shas))
    print(f"Contributions: {contributions} | unique commits found: {len(shas)}")
    if not HAS_PROFILE_TOKEN:
        print("WARNING: PROFILE_TOKEN is not set, private repositories and unmerged branches are not scanned")
    asof = dt.date.today().strftime("%d %b %Y")
    os.makedirs(OUT, exist_ok=True)
    for theme, suffix in (("dark", ""), ("light", "-light")):
        with open(os.path.join(OUT, f"summary{suffix}.svg"), "w", encoding="utf-8") as f:
            f.write(summary_svg(commits, repo_total, asof, THEMES[theme], since))
    lines = [f"# GitHub at a glance — {USER}", "", f"*As of {asof}. Updated daily by "
             "[`.github/workflows/stats.yml`](.github/workflows/stats.yml).*", "",
             "| Metric | Value |", "|:--|--:|", f"| Total commits | {commits:,} |", f"| Total repositories | {repo_total} |", "",
             "## Definitions", "",
             f"- **Total commits**: commits authored by the account (account created {since}). "
             + ("All branches of every accessible repository (own and others, public and private) are scanned, "
                "without counting the same commit twice." if HAS_PROFILE_TOKEN else
                "Public activity only: add the `PROFILE_TOKEN` secret to scan private repositories and all branches."),
             "- **Total repositories**: repositories owned by the account, forks excluded ("
             + ("public and private" if HAS_PROFILE_TOKEN else "public only") + ").", "",
             "## Public repositories", "", "| Repository | Created |", "|:--|:--|"]
    lines += [f"| [{r['name']}]({r['html_url']}) | {r['created_at'][:10]} |"
              for r in sorted(repos, key=lambda r: r["created_at"], reverse=True)]
    with open(os.path.join(ROOT, "STATS.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"OK: {commits} commits, {repo_total} repositories")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
        