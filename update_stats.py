"""Update the GitHub stats, package counts and "As of" date in README.md, then commit and push it.

    python update_stats.py             update README.md, commit it and push
    python update_stats.py --dry-run   show the numbers without changing anything

Only README.md is committed. If it has other edits you haven't committed, the numbers are updated
but nothing is committed or pushed, so unfinished text is never published.

Needs Python 3.9+, git, and the GitHub CLI logged in (`gh auth login`). No packages to install.

Counts the default branch of every repo you own or belong to, including private ones.
Only source files count as code (see CODE and SKIP). Merge commits count as commits, not lines.
Results are cached per commit outside this repo, so only the first run is slow.
Package counts are the public packages of PYPI_USER on PyPI and NPM_ORG on npm.
If any repo or package list can't be read, nothing is written, so the README never gets a partial count.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import xmlrpc.client
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

README = Path(__file__).resolve().parent / "README.md"

# Author names to count on commits that GitHub has not linked to any account
ALIASES = {"lochungtin", "timothy lo"}

PYPI_USER = "EnigmaOffline"  # https://pypi.org/user/EnigmaOffline/
NPM_ORG = "enigmaoffline"  # https://www.npmjs.com/org/enigmaoffline

# File types that count as code
CODE = set(
    ".py .js .jsx .mjs .cjs .ts .tsx .java .c .cc .cpp .h .hpp .cs .m .mm .html .css .scss "
    ".tex .sh .bat .ps1 .sql .yml .yaml .r .kt".split()
)

# Third-party and generated files that never count
SKIP = re.compile(
    r"(^|/)(node_modules|gxipy|dist|build|vendor|flow-typed|media|__pycache__|\.expo|\.next|venv|site-packages)/"
    r"|\.min\.(js|css)$|\.bundle\.js$|(^|/)deck\.html$",
    re.I,
)
GENERATED_HTML = 2000  # an HTML file changing this many lines in one commit is an export, not code

CLONE_LIMIT_KB = 200_000  # clone repos up to this size, read bigger ones through the API

RULES = hashlib.sha1(repr((sorted(CODE), SKIP.pattern, GENERATED_HTML)).encode()).hexdigest()[:8]
CACHE = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache") / "readme-stats" / f"{RULES}.json"

REPOS = """query($endCursor:String){viewer{id login repositories(first:100,after:$endCursor,
ownerAffiliations:[OWNER,COLLABORATOR,ORGANIZATION_MEMBER]){pageInfo{hasNextPage endCursor}
nodes{nameWithOwner diskUsage}}}}"""

MINE = """query($o:String!,$n:String!,$u:ID!,$endCursor:String){repository(owner:$o,name:$n){defaultBranchRef{
target{... on Commit{all:history{totalCount} history(author:{id:$u},first:100,after:$endCursor){
pageInfo{hasNextPage endCursor} nodes{oid parents{totalCount}}}}}}}}"""

EVERYONE = """query($o:String!,$n:String!,$endCursor:String){repository(owner:$o,name:$n){defaultBranchRef{
target{... on Commit{history(first:100,after:$endCursor){pageInfo{hasNextPage endCursor}
nodes{oid parents{totalCount} author{name user{login}}}}}}}}}"""


def run(args, tries=4):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    for attempt in range(tries):
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
        if r.returncode == 0:
            return r.stdout
        if attempt < tries - 1:
            time.sleep(3 * 2**attempt)
    raise RuntimeError(f"{' '.join(args[:3])} failed: {r.stderr.strip()[:300]}")


def graphql(query, **variables):
    """Run a query and return every page of the result."""
    args = ["gh", "api", "graphql", "--paginate", "-f", "query=" + query, "--jq", ".data"]
    for key, value in variables.items():
        args += ["-f", f"{key}={value}"]
    return [json.loads(line) for line in run(args).splitlines() if line]


def my_commits(repo, uid, login):
    """Return {commit id: is it a merge} for my commits on the default branch."""
    owner, name = repo.split("/")
    found, total = {}, 0
    for page in graphql(MINE, o=owner, n=name, u=uid):
        branch = page["repository"]["defaultBranchRef"]
        if not branch:
            return {}  # empty repo
        total = branch["target"]["all"]["totalCount"]
        for c in branch["target"]["history"]["nodes"]:
            found[c["oid"]] = c["parents"]["totalCount"] > 1
    # Look for unlinked commits, but only in my own repos and repos I have contributed to
    if total > len(found) and (found or owner == login):
        for page in graphql(EVERYONE, o=owner, n=name):
            for c in page["repository"]["defaultBranchRef"]["target"]["history"]["nodes"]:
                if not c["author"]["user"] and (c["author"]["name"] or "").lower() in ALIASES:
                    found[c["oid"]] = c["parents"]["totalCount"] > 1
    return found


def count(files):
    """Add up (added, deleted) over the files that count as code."""
    added = deleted = 0
    for path, a, d in files:
        ext = os.path.splitext(path)[1].lower()
        if ext not in CODE or SKIP.search(path) or (ext == ".html" and max(a, d) >= GENERATED_HTML):
            continue
        added += a
        deleted += d
    return [added, deleted]


def lines_from_clone(repo, wanted):
    with tempfile.TemporaryDirectory(prefix="readme-stats-", ignore_cleanup_errors=True) as tmp:
        target = os.path.join(tmp, "repo.git")
        run(["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
             "clone", "-q", "--bare", "--single-branch", f"https://github.com/{repo}.git", target], tries=1)
        log = run(["git", "-C", target, "-c", "core.quotepath=off", "log", "HEAD", "--no-merges", "--numstat", "-M",
                   "--format=%x01%H"])
    result = {}
    for block in log.split("\x01")[1:]:
        oid, *rows = block.split("\n")
        if oid not in wanted:
            continue
        files = []
        for row in rows:
            cols = row.split("\t")
            if len(cols) == 3 and cols[0] != "-":  # "-" marks a binary file
                path = re.sub(r"\{.*? => (.*?)\}", r"\1", cols[2]).split(" => ")[-1]
                files.append((path, int(cols[0]), int(cols[1])))
        result[oid] = count(files)
    return result


def lines_from_api(repo, oid):
    for attempt in range(3):
        out = run(["gh", "api", "--paginate", f"repos/{repo}/commits/{oid}?per_page=300",
                   "--jq", "(.stats.total|@json),(.files[]|[.filename,.additions,.deletions]|@json)"])
        rows = [json.loads(line) for line in out.splitlines() if line]
        files = [r for r in rows if isinstance(r, list)]
        if files or not any(rows):  # GitHub sometimes sends no files for a commit that has changes
            return {oid: count(files)}
        time.sleep(3 * 2**attempt)
    raise RuntimeError(f"GitHub returned no file list for commit {oid[:8]}")


def fetch(url, data=None, tries=3):
    headers = {"Content-Type": "text/xml"} if data else {}
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=30) as r:
                return r.read()
        except OSError as e:  # includes HTTP errors and timeouts
            error = e
        if attempt < tries - 1:
            time.sleep(3 * 2**attempt)
    raise RuntimeError(f"could not read {url}: {error}")


def count_packages():
    """Return (PyPI packages, npm packages). Uses their APIs because the web pages block scripts."""
    try:
        reply = fetch("https://pypi.org/pypi", xmlrpc.client.dumps((PYPI_USER,), "user_packages").encode())
        pypi = {name for _role, name in xmlrpc.client.loads(reply)[0][0]}
        npm = json.loads(fetch(f"https://registry.npmjs.org/-/org/{NPM_ORG}/package"))
    except (xmlrpc.client.Error, ValueError) as e:
        raise RuntimeError(f"could not understand the package list: {e}")
    if not pypi or not npm:
        raise RuntimeError(f"no packages found on {'npm' if pypi else 'PyPI'}, so README.md was not changed")
    return len(pypi), len(npm)


def replace_date(text, day):
    """Set the date in the GitHub Stats heading, keeping the line the same width."""
    pattern = re.compile(r"\[GitHub Stats(?: \(As of [^)\r\n]*\))?\] ─+")
    if len(pattern.findall(text)) != 1:
        raise RuntimeError(f"expected exactly one [GitHub Stats] heading in {README.name}")
    heading = f"[GitHub Stats (As of {day:%d-%m-%Y})] "
    return pattern.sub(lambda m: heading.ljust(len(m[0]), "─"), text)


def replace_value(text, label, value):
    """Swap the value on a dotted line, keeping the line the same width."""
    pattern = re.compile(rf"([├└]─ {re.escape(label)}: )(\.+ [^\r\n]*)")
    if len(pattern.findall(text)) != 1:
        raise RuntimeError(f'expected exactly one "{label}" line in {README.name}')

    def swap(m):
        width = len(m[2].rstrip())
        return m[1] + "." * max(width - len(value) - 1, 1) + " " + value

    return pattern.sub(swap, text)


def git(*args):
    return run(["git", "-C", str(README.parent), *args], tries=1)


def with_stats(text, day, commits, added, deleted, pypi, npm):
    text = replace_date(text, day)
    text = replace_value(text, "Commits", f"{commits:,}")
    text = replace_value(text, "Lines of Code", f"{added - deleted:,} ({added:,}++, {deleted:,}--)")
    text = replace_value(text, "Packages.PyPI.Count", f"{pypi:,}")
    return replace_value(text, "Packages.NPM.Count", f"{npm:,}")


def collect():
    """Return (commits, lines added, lines deleted) across all my repos."""
    pages = graphql(REPOS)
    uid, login = pages[0]["viewer"]["id"], pages[0]["viewer"]["login"]
    size = {r["nameWithOwner"]: r["diskUsage"] or 0 for p in pages for r in p["viewer"]["repositories"]["nodes"]}

    print(f"Finding commits in {len(size)} repos...")
    commits, home = {}, {}
    with ThreadPoolExecutor(8) as pool:
        for repo, found in zip(size, pool.map(lambda r: my_commits(r, uid, login), size)):
            for oid, is_merge in found.items():
                if oid not in commits:  # a commit can appear in more than one repo
                    commits[oid], home[oid] = is_merge, repo

    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    todo = {}
    for oid, is_merge in commits.items():
        if not is_merge and oid not in cache:
            todo.setdefault(home[oid], []).append(oid)

    if todo:
        print(f"Counting lines in {sum(map(len, todo.values()))} new commits...")
        errors = []
        # A few new commits are quicker through the API; otherwise clone, unless the repo is huge
        clones = {r: set(o) for r, o in todo.items() if len(o) > 5 and size[r] <= CLONE_LIMIT_KB
                  or not cache and size[r] <= CLONE_LIMIT_KB}
        with ThreadPoolExecutor(6) as git_pool, ThreadPoolExecutor(10) as api_pool:
            jobs = [git_pool.submit(lines_from_clone, r, o) for r, o in clones.items()]
            jobs += [api_pool.submit(lines_from_api, r, o) for r, oids in todo.items() if r not in clones for o in oids]
            for job in jobs:
                try:
                    cache.update(job.result())
                except Exception as e:
                    errors.append(str(e))
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(cache))
        missing = [o for oids in todo.values() for o in oids if o not in cache]
        if errors or missing:
            raise RuntimeError(f"{len(missing)} commits could not be read, so README.md was not changed. "
                               f"Run it again to retry just those. {errors[0] if errors else ''}")

    lines = [cache[oid] for oid, is_merge in commits.items() if not is_merge]
    added, deleted = sum(a for a, _ in lines), sum(d for _, d in lines)
    return len(commits), added, deleted


def main():
    parser = argparse.ArgumentParser(description="Update the stats in README.md, commit and push")
    parser.add_argument("--dry-run", action="store_true", help="show the numbers without changing anything")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    if not args.dry_run:
        git("fetch", "-q")
        if int(git("rev-list", "--count", "HEAD..@{upstream}")):
            raise RuntimeError("GitHub has newer commits than this folder. Run `git pull` first, then try again.")

    today = date.today()
    pypi, npm = count_packages()
    commits, added, deleted = collect()

    def updated(text):
        return with_stats(text, today, commits, added, deleted, pypi, npm)

    # Bytes in, bytes out, so line endings stay exactly as they are
    old = README.read_bytes().decode("utf-8")
    committed = git("show", "HEAD:./README.md")
    if updated(old) == old and updated(committed) == committed:
        print(f"README.md is already up to date ({commits:,} commits).")
        return

    commits += 1  # the commit that publishes this update counts too
    new = updated(old)
    print(f"  As of: {today:%d-%m-%Y}")
    print(f"  Commits: {commits:,} (including this update)")
    print(f"  Lines of Code: {added - deleted:,} ({added:,}++, {deleted:,}--)")
    print(f"  Packages: {pypi:,} on PyPI, {npm:,} on npm")
    if args.dry_run:
        print("Dry run: nothing was changed.")
        return
    README.write_bytes(new.encode("utf-8"))

    if updated(committed) != new.replace("\r\n", "\n"):
        print("README.md updated, but not committed or pushed, because it has other edits you haven't committed.")
        return
    if git("status", "--porcelain", "--", "README.md"):
        git("commit", "-q", "-m", "Update GitHub stats", "--", "README.md")
    try:
        git("push", "-q")
    except RuntimeError as e:
        raise RuntimeError(f"README.md is committed but could not be pushed. Run this again to retry. {e}")
    print("README.md updated, committed and pushed.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, FileNotFoundError) as e:
        sys.exit(f"Error: {e}")
