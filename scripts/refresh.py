#!/usr/bin/env python3
"""Refresh the public portfolio using GitHub CLI and Python's standard library."""

import argparse
import csv
import io
import json
import re
import subprocess
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile


ACCOUNT = "iyazici00"
ROOT = Path(__file__).resolve().parents[1]
REVIEWED_LICENSES = {
    "tonydzi/whatsapp-mcp-kit": (
        "ad2c1b03ec1566107eb6cf6aebd1cb2a8c3a9e79",
        "MIT",
        "https://github.com/tonydzi/whatsapp-mcp-kit/blob/910d0f3e91e1b1ed618f62ed3feebc426807632b/LICENSE",
    ),
}
FIELDS = (
    "repository", "repository_url", "pr_number", "title", "pr_url",
    "merged_at", "license_spdx", "license_source", "category", "primary_language",
)
DETAILS = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on PullRequest {
      id number title url mergedAt
      author { login }
      repository {
        nameWithOwner url visibility
        licenseInfo { spdxId }
        licenseFile: object(expression: "HEAD:LICENSE") { oid }
        primaryLanguage { name }
      }
      files(first: 50) { nodes { path } }
    }
  }
}
"""


def api(*args, payload=None):
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", *args],
        input=json.dumps(payload) if payload is not None else None,
        capture_output=True, encoding="utf-8", check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "GitHub CLI request failed.")
    response = json.loads(result.stdout)
    if isinstance(response, dict) and response.get("errors"):
        raise RuntimeError("GitHub GraphQL returned errors.")
    return response


def search(start, end):
    query = f"is:pr is:merged is:public author:{ACCOUNT} -user:{ACCOUNT} merged:{start}..{end}"
    pages = api(
        "--method", "GET", "search/issues", "-f", f"q={query}",
        "-F", "per_page=100", "--paginate", "--slurp",
    )
    if not pages or any(page["incomplete_results"] for page in pages):
        raise RuntimeError("GitHub reported incomplete search results.")
    total = pages[0]["total_count"]
    if total > 1000:
        if start == end:
            raise RuntimeError("GitHub search limit exceeded for one day.")
        middle = start + (end - start) // 2
        return search(start, middle) + search(middle + timedelta(days=1), end)
    items = [item["node_id"] for page in pages for item in page["items"]]
    if any(page["total_count"] != total for page in pages) or len(set(items)) != total or len(items) != total:
        raise RuntimeError("Search results changed during pagination. Rerun the refresh.")
    return items


def category(title, paths):
    title = title.casefold()
    paths = [path.casefold() for path in paths]
    if re.match(r"^(docs?|documentation)\b|^document\s", title) or re.search(r"\b(typo|docblock)\b", title):
        return "Documentation"
    if re.match(r"^tests?\b|^(add|cover|verify|pin) .*\btests?\b", title):
        return "Testing"
    if re.match(r"^feat\b", title):
        return "Feature"
    if paths and all(path.endswith((".md", ".rst", ".adoc", ".mdx")) for path in paths):
        return "Documentation"
    if re.match(r"^(fix|validate|preserve|reject|catch)\b", title):
        return "Bug fix and reliability"
    if re.search(r"\b(add|accept)\b.*(?:--|option|flag)", title):
        return "Feature"
    return "Tooling and maintenance"


def pull_requests(start, end):
    ids = list(dict.fromkeys(search(start, end)))
    rows = {}
    for offset in range(0, len(ids), 40):
        batch = ids[offset:offset + 40]
        result = api("graphql", "--input", "-", payload={"query": DETAILS, "variables": {"ids": batch}})
        nodes = result["data"]["nodes"]
        if any(not node or "id" not in node for node in nodes) or {node["id"] for node in nodes} != set(batch):
            raise RuntimeError("GitHub did not return all requested pull requests.")
        for pr in nodes:
            repo = pr["repository"]
            owner = repo["nameWithOwner"].split("/")[0].casefold()
            if repo["visibility"] != "PUBLIC" or owner == ACCOUNT or (pr["author"] or {}).get("login", "").casefold() != ACCOUNT:
                continue
            merged_at = pr["mergedAt"]
            if not merged_at or not start <= date.fromisoformat(merged_at[:10]) <= end:
                continue
            title = " ".join(pr["title"].split())
            license_id = (repo["licenseInfo"] or {}).get("spdxId")
            license_source = ""
            if license_id in (None, "NOASSERTION", "OTHER", ""):
                license_id = ""
                reviewed = REVIEWED_LICENSES.get(repo["nameWithOwner"].casefold())
                if reviewed and (repo["licenseFile"] or {}).get("oid") == reviewed[0]:
                    _, license_id, license_source = reviewed
            paths = [file["path"] for file in pr["files"]["nodes"]]
            rows[pr["url"].casefold()] = {
                "repository": repo["nameWithOwner"],
                "repository_url": repo["url"],
                "pr_number": pr["number"],
                "title": title,
                "pr_url": pr["url"],
                "merged_at": merged_at,
                "license_spdx": license_id,
                "license_source": license_source,
                "category": category(title, paths),
                "primary_language": (repo["primaryLanguage"] or {}).get("name", ""),
            }
    return sorted(rows.values(), key=lambda row: (row["merged_at"], row["pr_url"]), reverse=True)


def markdown_text(value):
    return re.sub(r"([\\`*_{}\[\]()<>|&])", r"\\\1", value)


def history(rows):
    lines = [
        "# Complete Contribution History", "",
        "Merged pull requests in third-party public repositories for the latest refreshed 12-month window. "
        "Merge dates are UTC. Licenses use GitHub's detection or link to the reviewed license file.", "",
        "| Merged (UTC) | Repository | Pull request | Category | Repository license |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        license_label = row["license_spdx"] or "Unverified"
        if row["license_source"]:
            license_label = f"[{license_label}]({row['license_source']})"
        lines.append(
            f"| {row['merged_at'][:10]} | [{row['repository']}]({row['repository_url']}) | "
            f"[#{row['pr_number']} {markdown_text(row['title'])}]({row['pr_url']}) | "
            f"{row['category']} | {license_label} |"
        )
    unverified_repos = {row["repository"]: row["repository_url"] for row in rows if not row["license_spdx"]}
    lines += ["", "## Repositories with unverified licenses", ""]
    if unverified_repos:
        lines.extend(f"- [{repo}]({unverified_repos[repo]})" for repo in sorted(unverified_repos, key=str.casefold))
    else:
        lines.append("A license was verified for every repository in this snapshot.")
    return "\n".join(lines) + "\n"


def csv_data(rows):
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FIELDS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({
            **row,
            "title": "'" + row["title"] if row["title"].startswith(("=", "+", "-", "@")) else row["title"],
        })
    return output.getvalue()


def statistics(rows):
    repos = {row["repository"] for row in rows}
    categories = Counter(row["category"] for row in rows)
    languages = Counter(row["primary_language"] or "Unclassified" for row in rows)
    return "\n".join([
        "", "| Metric | Count |", "| --- | ---: |",
        f"| Verified merged pull requests | {len(rows)} |",
        f"| Unique public repositories | {len(repos)} |", "",
        "| Contribution category | Pull requests |", "| --- | ---: |",
        *(f"| {name} | {count} |" for name, count in sorted(categories.items(), key=lambda item: (-item[1], item[0]))),
        "", "| Primary repository language | Pull requests |", "| --- | ---: |",
        *(f"| {name} | {count} |" for name, count in sorted(languages.items(), key=lambda item: (-item[1], item[0]))),
        "",
    ])


def update(readme, rows):
    start = "<!-- statistics:start -->"
    end = "<!-- statistics:end -->"
    original = readme.read_text(encoding="utf-8")
    if original.count(start) != 1 or original.count(end) != 1 or original.index(start) > original.index(end):
        raise RuntimeError("README statistics markers are missing or out of order.")
    generated = original[:original.index(start) + len(start)] + statistics(rows) + original[original.index(end):]
    files = {
        ROOT / "README.md": generated,
        ROOT / "CONTRIBUTIONS.md": history(rows),
        ROOT / "contributions.csv": csv_data(rows),
    }
    for path, data in files.items():
        if path.exists() and path.read_text(encoding="utf-8") == data:
            continue
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temp.write(data.encode("utf-8"))
        Path(temp.name).replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify API data without writing files.")
    args = parser.parse_args()
    end = datetime.now(timezone.utc).date()
    start = end.replace(year=end.year - 1, day=28 if (end.month, end.day) == (2, 29) else end.day)
    rows = pull_requests(start, end)
    if not args.check:
        update(ROOT / "README.md", rows)
    print(f"{len(rows)} verified PRs across {len({row['repository'] for row in rows})} repositories ({start} through {end} UTC).")


if __name__ == "__main__":
    main()
