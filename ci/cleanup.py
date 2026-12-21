"""Delete only the unchanged development branch of a verified main release."""
import argparse
import json
import re
import subprocess


DEVELOPMENT = re.compile(r"(?:feat|feature|fix|hotfix|perf|refactor|test|docs|ci|build|chore|dev|codex)/[A-Za-z0-9._/-]+")


def candidate(pr, repo, sha, default, branches, opened):
    head, base = pr["head"], pr["base"]
    name = head["ref"]
    if not (pr["state"] == "closed" and pr["merged_at"] and pr["merge_commit_sha"] == sha
            and base["ref"] == "main" and default == "main"
            and all((side["repo"] or {}).get("full_name") == repo for side in (head, base))):
        return "not a merged PR from this repository into main"
    if not DEVELOPMENT.fullmatch(name) or name == default:
        return "outside development namespaces"
    branch = next((b for b in branches if b["name"] == name), None)
    if not branch:
        return "already removed"
    if branch["protected"] or branch["commit"]["sha"] != head["sha"]:
        return "protected or changed since merge"
    if any(p["base"]["ref"] == name or
           (p["head"]["ref"] == name and (p["head"]["repo"] or {}).get("full_name") == repo)
           for p in opened):
        return "another open PR uses this branch"
    return None


def delete(remote, name, expected):
    # Compare and delete atomically. A push between the API read and this
    # command must leave the new tip untouched.
    ref = "refs/heads/" + name
    subprocess.run(["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                    "push", "--force-with-lease=" + ref + ":" + expected, remote, ":" + ref],
                   check=True, capture_output=True, text=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo")
    parser.add_argument("tag")
    parser.add_argument("sha")
    parser.add_argument("--apply", action="store_true", help="perform the deletion (default is preview)")
    args = parser.parse_args()
    if not (re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo)
            and re.fullmatch(r"v\d+\.\d+\.\d+", args.tag)
            and re.fullmatch("[0-9a-f]{40}", args.sha)):
        parser.error("expected owner/repo, vX.Y.N and the full release commit SHA")

    def api(path="", pages=False):
        cmd = ["gh", "api", "repos/" + args.repo + path]
        if pages:
            cmd.extend(["--paginate", "--slurp"])
        data = json.loads(subprocess.check_output(cmd))
        return [item for page in data for item in page] if pages else data

    release = api("/releases/tags/" + args.tag)
    if (release["draft"] or release["prerelease"] or not release["published_at"]
            or release["tag_name"] != args.tag or api("/commits/" + args.tag)["sha"] != args.sha):
        raise SystemExit("not a stable release of the expected commit")
    pulls = api(f"/commits/{args.sha}/pulls?per_page=100", pages=True)
    matches = [p for p in pulls if p["merge_commit_sha"] == args.sha and p["merged_at"]]
    if len(matches) != 1:
        print("Skip cleanup: no unique merged PR for this release")
        return
    pr = matches[0]
    reason = candidate(pr, args.repo, args.sha, api()["default_branch"],
                       api("/branches?per_page=100", pages=True),
                       api("/pulls?state=open&per_page=100", pages=True))
    if reason:
        print(f"Skip PR #{pr['number']}: {reason}")
        return
    name, tip = pr["head"]["ref"], pr["head"]["sha"]
    print(f"{args.tag} PR #{pr['number']}: {name} at {tip}", flush=True)
    if args.apply:
        try:
            delete(f"https://github.com/{args.repo}.git", name, tip)
        except subprocess.CalledProcessError as error:
            raise SystemExit(error.stderr) from error
        print("Deleted the released branch")
    else:
        print("Preview only")


if __name__ == "__main__":
    main()
