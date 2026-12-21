"""Local clone of the gitops-manifests repo. All git operations go through here."""

from __future__ import annotations

import asyncio
import base64
import re
import shutil
from pathlib import Path

SHA_RE = re.compile(r"^[0-9a-f]{4,40}$")
PATH_RE = re.compile(r"^[A-Za-z0-9_.\-/]+$")


class GitError(RuntimeError):
    pass


class GitRepo:
    def __init__(self, url: str, workdir: Path, branch: str = "main", token: str = "",
                 author: tuple[str, str] = ("devon-agent", "devon-agent@localhost")):
        self.url, self.dir, self.branch, self.token = url, Path(workdir), branch, token
        self.author = author
        self.lock = asyncio.Lock()

    def _auth(self) -> list[str]:
        if not self.token:
            return []
        basic = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        return ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]

    async def git(self, *args: str, check: bool = True, cwd: Path | None = None) -> str:
        cmd = ["git", *self._auth(), "-c", f"user.name={self.author[0]}", "-c", f"user.email={self.author[1]}", *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(cwd or self.dir), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(self.dir.parent)})
        out, _ = await proc.communicate()
        text = out.decode(errors="replace")
        if check and proc.returncode != 0:
            raise GitError(f"git {' '.join(args[:3])} failed: {text.strip()[:500]}")
        return text

    async def sync(self) -> str:
        """Clone if needed, then hard-reset to the remote branch. Returns HEAD sha."""
        async with self.lock:
            if not (self.dir / ".git").exists():
                self.dir.parent.mkdir(parents=True, exist_ok=True)
                await self.git("clone", "-q", "-b", self.branch, self.url, str(self.dir), cwd=self.dir.parent)
            # An existing clone may point at an old repo; follow the configured one.
            await self.git("remote", "set-url", "origin", self.url)
            await self.git("fetch", "-q", "origin", self.branch)
            await self._unwedge()
            await self.git("checkout", "-q", "-B", self.branch, f"origin/{self.branch}")
            await self.git("reset", "-q", "--hard", f"origin/{self.branch}")
            await self.git("clean", "-qfd")
            return (await self.git("rev-parse", "HEAD")).strip()

    async def _unwedge(self) -> None:
        """Leave any half-finished revert/merge (e.g. after a conflict or a crash mid-operation).
        Without this, every later checkout fails and Devon loses git until someone cleans the clone."""
        for args in (("revert", "--abort"), ("cherry-pick", "--abort"), ("merge", "--abort")):
            await self.git(*args, check=False)
        await self.git("reset", "-q", "--hard", check=False)

    async def is_ancestor(self, sha: str, descendant: str) -> bool:
        """True if `sha` is part of `descendant`'s history (fetching first, so new commits are known)."""
        if not (SHA_RE.match(sha) and SHA_RE.match(descendant)):
            return False
        async with self.lock:
            await self.git("fetch", "-q", "origin", self.branch, check=False)
            proc = await asyncio.create_subprocess_exec("git", "merge-base", "--is-ancestor", sha, descendant,
                                                        cwd=str(self.dir), stdout=asyncio.subprocess.DEVNULL,
                                                        stderr=asyncio.subprocess.DEVNULL)
            return await proc.wait() == 0

    async def changed_since(self, base: str, path: str) -> list[str]:
        """Files under `path` that differ between `base` and the remote branch as it is now."""
        if not SHA_RE.fullmatch(base) or not PATH_RE.fullmatch(path):
            raise GitError("invalid revision or path")
        async with self.lock:
            await self.git("fetch", "-q", "origin", self.branch)
            return (await self.git("diff", "--name-only", "--no-renames", base, f"origin/{self.branch}", "--", path)).splitlines()

    # --- read operations (used by investigator tools) ----------------------
    async def log(self, path: str = "", n: int = 10) -> str:
        if path and not PATH_RE.match(path):
            raise GitError("invalid path")
        args = ["log", f"-n{min(int(n), 30)}", "--date=iso-strict", "--format=%h %ad %an%n    %s", "--stat=100"]
        return await self.git(*args, *(["--", path] if path else []))

    async def show(self, sha: str) -> str:
        if not SHA_RE.match(sha):
            raise GitError("invalid commit sha")
        return await self.git("show", "--date=iso-strict", "--format=commit %H%nAuthor: %an%nDate: %ad%n%n    %s%n", sha)

    async def commit_author(self, sha) -> dict | None:
        """Who made a commit and when, as git recorded it. None if the commit isn't in the repo."""
        if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{7,40}", sha)):
            return None
        try:
            name, _, ts = (await self.git("show", "-s", "--format=%an%x00%at", f"{sha}^{{commit}}")).strip().partition("\0")
            return {"name": name[:100], "ts": int(ts)} if name else None
        except (GitError, ValueError, OSError):
            return None

    async def check_suspect(self, base: str, suspect, files, detected_at: float) -> dict | None:
        """Is the commit the model blames a plausible cause? Plain git facts, no model: it is part of the deployed
        history, it is older than the problem, and it changed one of `files` (this service's manifests).
        None when no commit is blamed. "failed" means a fact is wrong; "unknown" means git could not answer."""
        if suspect is None or (isinstance(suspect, str) and suspect.strip().lower() in ("", "null", "none", "n/a")):
            return None

        def result(status: str, detail: str) -> dict:
            return {"status": status, "detail": detail}
        if not (isinstance(suspect, str) and re.fullmatch(r"[0-9a-f]{7,40}", suspect)):
            return result("failed", "the blamed commit is not a valid commit id")
        short = suspect[:8]
        try:
            if not SHA_RE.fullmatch(base):
                raise GitError("invalid base revision")
            # Answers from the deployed history only, so a commit on an unmerged branch doesn't count.
            history = (await self.git("rev-list", base)).split()
            sha = next((c for c in history if c.startswith(suspect)), None)
            if sha is None:
                return result("failed", f"commit {short} is not in the deployed history")
            if int((await self.git("show", "-s", "--format=%ct", sha)).strip()) > detected_at + 60:
                return result("failed", f"commit {short} was made after the problem started")
            # Against the first parent, so a merge commit counts as everything it brought in.
            changed = (await self.git("show", "--first-parent", "-m", "--format=", "--name-only", "--no-renames", sha)).split("\n")
        except (GitError, ValueError, OSError) as e:
            return result("unknown", f"git could not check commit {short} ({type(e).__name__})")
        if not set(changed) & set(files):
            return result("failed", f"commit {short} changed none of this service's files")
        return result("passed", f"commit {short} is deployed, is older than the problem and changed this service's files")

    async def restores_previous(self, base: str, suspect: str, path: str, before: str, after: str,
                                detected_at: float, lookback_s: int) -> bool:
        """Verify the proposed edit against immutable Git objects, independently of the model's account."""
        if not (SHA_RE.fullmatch(base) and isinstance(suspect, str) and re.fullmatch(r"[0-9a-f]{7,40}", suspect)):
            return False
        if not PATH_RE.fullmatch(path) or ".." in path.split("/") or path.startswith("/"):
            return False
        try:
            # Use the last change to this file on the deployed branch, including squash or merge commits.
            entry = await self.git("log", "--first-parent", "-1", "--format=%H %ct", base, "--", path)
            sha, timestamp = entry.split()
            if not sha.startswith(suspect) or not detected_at - lookback_s <= int(timestamp) <= detected_at + 60:
                return False
            paths = await self.git("diff", "--name-only", "--no-renames", f"{sha}^1", sha, "--")
            return (paths.splitlines() == [path]
                    and await self.git("show", f"{base}:{path}") == before
                    and await self.git("show", f"{sha}^1:{path}") == after)
        except (GitError, ValueError, OSError):
            return False  # missing history or a root commit needs a person

    def read(self, path: str) -> str:
        p = self._safe(path)
        return p.read_text()

    def list_files(self, sub: str) -> list[str]:
        base = self._safe(sub)
        return sorted(str(p.relative_to(self.dir)) for p in base.rglob("*") if p.is_file())

    def _safe(self, rel: str) -> Path:
        if not PATH_RE.match(rel) or ".." in rel.split("/"):
            raise GitError(f"invalid path {rel!r}")
        p = (self.dir / rel).resolve()
        if not str(p).startswith(str(self.dir.resolve())):
            raise GitError("path escapes repo")
        return p

    async def export_merge(self, number: int, head_sha: str, sub: str, main_dir: Path, pr_dir: Path) -> dict:
        """Write `sub`/ from the remote branch, and from that branch with pull request `number` merged in, to two
        folders. Works on git objects only: the checkout never sees the pull request. Returns the tree ids."""
        from agent.premerge import extract
        if not SHA_RE.fullmatch(head_sha):
            raise GitError("invalid head sha")
        async with self.lock:
            await self.git("fetch", "-q", "origin", self.branch, f"+refs/pull/{int(number)}/head:refs/devon/pr-{int(number)}")
            head = (await self.git("rev-parse", f"refs/devon/pr-{int(number)}")).strip()
            if head != head_sha:
                raise GitError("the pull request changed while it was being read")
            base = (await self.git("rev-parse", f"origin/{self.branch}")).strip()
            rc, out = await self._raw("merge-tree", "--write-tree", base, head)
            if rc not in (0, 1):
                raise GitError(f"git merge-tree failed: {out.decode(errors='replace')[:300]}")
            main_tree = (await self.git("rev-parse", f"{base}:{sub}")).strip()
            if rc == 1:
                return {"conflict": True, "main": main_tree, "pr": "conflict"}
            merged = out.decode().split()[0]
            pr_tree = (await self.git("rev-parse", f"{merged}:{sub}")).strip()
            for tree, dest in ((base, main_dir), (merged, pr_dir)):
                rc, data = await self._raw("archive", "--format=tar", tree, sub)
                if rc != 0:
                    raise GitError(f"git archive failed: {data.decode(errors='replace')[:300]}")
                extract(data, dest)
            return {"conflict": False, "main": main_tree, "pr": pr_tree}

    async def _raw(self, *args: str) -> tuple[int, bytes]:
        """Exit code and unmixed stdout, for output that is data. Local commands only (no credentials)."""
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=str(self.dir), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(self.dir.parent)})
        out, err = await proc.communicate()
        return proc.returncode, out or (err if proc.returncode else b"")

    # --- write operations (only used after validation / approval) ----------
    async def commit_branch(self, branch: str, files: dict[str, str], message: str, base: str | None = None) -> str:
        """Create `branch` from the investigated revision (default origin/main) and push it. Returns sha.

        Done in a separate worktree: the main checkout stays on main, so another incident reading
        manifests (evidence, gate) at the same time never sees this branch's unmerged change."""
        if not re.fullmatch(r"[A-Za-z0-9._/\-]+", branch) or ".." in branch:
            raise GitError(f"invalid branch name {branch!r}")
        if base is not None and not SHA_RE.fullmatch(base):
            raise GitError("invalid base revision")
        async with self.lock:
            await self.git("fetch", "-q", "origin", self.branch)
            wt = self.dir.parent / f".wt-{branch.replace('/', '-')}"
            await self.git("worktree", "prune", check=False)
            if wt.exists():
                shutil.rmtree(wt)
            await self.git("worktree", "add", "-q", "-f", "-B", branch, str(wt), base or f"origin/{self.branch}")
            try:
                for rel, content in files.items():
                    self._safe(rel)  # same path rules as the main checkout
                    p = (wt / rel).resolve()
                    if not p.is_relative_to(wt.resolve()):
                        raise GitError("path escapes repo")
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content)
                await self.git("add", "-A", cwd=wt)
                await self.git("commit", "-q", "-m", message, cwd=wt)
                sha = (await self.git("rev-parse", "HEAD", cwd=wt)).strip()
                await self.git("push", "-q", "-f", "origin", f"{branch}:{branch}", cwd=wt)
                return sha
            finally:
                await self.git("worktree", "remove", "--force", str(wt), check=False)
                if wt.exists():
                    shutil.rmtree(wt, ignore_errors=True)

    async def revert(self, sha: str, message: str) -> str:
        if not SHA_RE.match(sha):
            raise GitError("invalid sha")
        async with self.lock:
            await self.git("fetch", "-q", "origin", self.branch)
            await self._unwedge()
            await self.git("checkout", "-q", "-B", self.branch, f"origin/{self.branch}")
            try:
                await self.git("revert", "--no-edit", sha)
                await self.git("commit", "--amend", "-q", "-m", message)
                await self.git("push", "-q", "origin", f"{self.branch}:{self.branch}")
            except GitError:
                # e.g. a later commit touched the same lines: leave the clone usable, report the failure.
                await self._unwedge()
                await self.git("checkout", "-q", "-B", self.branch, f"origin/{self.branch}", check=False)
                raise
            return (await self.git("rev-parse", "HEAD")).strip()

    async def commit_main(self, files: dict[str, str], message: str) -> str:
        """Direct commit to main. Only used for runbooks/postmortems (not synced by ArgoCD)."""
        for rel in files:
            if not rel.startswith("runbooks/"):
                raise GitError("direct commits are only allowed under runbooks/")
        async with self.lock:
            await self.git("fetch", "-q", "origin", self.branch)
            await self.git("checkout", "-q", "-B", self.branch, f"origin/{self.branch}")
            for rel, content in files.items():
                p = self._safe(rel)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content)
            await self.git("add", "-A")
            await self.git("commit", "-q", "-m", message)
            await self.git("push", "-q", "origin", f"{self.branch}:{self.branch}")
            return (await self.git("rev-parse", "HEAD")).strip()
