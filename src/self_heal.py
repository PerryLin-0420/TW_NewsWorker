"""
Self-heal — post-run repair of RSS source and email failures by a Claude agent.

Runs after the pipeline and the monitor have finished, so it never delays the digest.
  1. Re-check each failure; transient ones and credential problems (Gmail auth,
     missing .env) are dropped, since code changes cannot fix them.
  2. The agent (claude CLI, pinned model) edits a throwaway git worktree. It may only
     change config.json and src/*.py, and .env is not in that worktree.
  3. This module verifies the result itself instead of trusting the agent's report;
     only a verified change is committed and fast-forwarded onto the checked-out branch.

Verification entry point (also what the agent runs):
  python -m src.self_heal --verify [--sources NAME ...] [--email]
"""
import argparse
import concurrent.futures as cf
import json
import logging
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from src.claude_cli import _MODEL, find_claude_exe

ROOT = Path(__file__).parent.parent

logger = logging.getLogger("self_heal")

_VERIFY_CMD = "python -m src.self_heal --verify"
_PROBE_CMD = "python -m src.self_heal --probe"
_AGENT_TOOLS = ["Read", "Edit", "Glob", "Grep", "WebFetch", "WebSearch",
                f"Bash({_VERIFY_CMD})", f"Bash({_VERIFY_CMD} *)", f"Bash({_PROBE_CMD} *)"]
_EMAIL_CHECK_SUBJECT = "[News Worker] self-heal email check"

_PROMPT = """\
You are repairing News Worker, a daily Python job that crawls finance RSS feeds and
emails a digest. The current directory is a disposable git worktree of it.
The last run hit the problems below. Find the root cause and fix it.

Problems:
{issues}

Recent log of that run:
{log}

Rules:
- Only edit config.json and src/*.py. Do not create other files and do not run git.
- Never remove or rename a source in config.json. If a feed moved, find the publisher's
  current official feed URL (WebSearch / WebFetch) and update its "url" only.
- Credentials live in .env, which is not in this worktree; never try to read or change them.
- To see what a URL really returns with the crawler's own headers (status, content type,
  start of body), run: python -m src.self_heal --probe "<url>"
- A site that blocks the crawler (HTTP 401/403, bot challenge, paywall) is not fixable:
  never spoof a browser User-Agent or otherwise work around the block.
- Keep the change minimal and match the existing code style.
- Check your fix with exactly this command (it exits 0 only when the fix holds):
  {verify_cmd}
- If the problem cannot be fixed in code or config (site down, paywall, network), change nothing.
- Finish with a line containing only REPORT: followed by at most 3 lines in English
  (root cause and what you changed). That block becomes the commit message body, so it
  must be English even if you otherwise answer in another language.
"""


def _load_config() -> dict:
    with open(ROOT / "config.json", encoding="utf-8") as f:
        return json.load(f)


def _git(*args: str, cwd: Path = ROOT, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


# ── Checks (shared by the pre-check, the agent and the final verification) ──────

def fetch_errors(sources: list[dict]) -> dict[str, str | None]:
    """Fetch every given source once; {name: error or None}."""
    from src import crawler
    c = crawler._load_config()["crawler"]
    with cf.ThreadPoolExecutor(max_workers=c.get("max_fetch_workers", 12)) as pool:
        results = list(pool.map(
            lambda s: crawler._fetch_source(s, c["max_articles_per_source"],
                                            c["request_timeout"], None),
            sources))
    return {r["name"]: r["error"] for r in results}


def probe(url: str) -> None:
    """Print what a URL returns to the crawler: status, content type, start of body."""
    import requests
    from src import crawler
    try:
        r = requests.get(url, timeout=20, headers=crawler._HEADERS)
        print(f"HTTP {r.status_code} | {r.headers.get('content-type')} | {len(r.text)} chars")
        print(r.text[:800])
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}")


def recheck_sources(names: list[str]) -> dict[str, str]:
    """Sources among `names` that still fail now; {name: error}."""
    sources = [s for s in _load_config()["rss_sources"] if s["name"] in names]
    return {n: e for n, e in fetch_errors(sources).items() if e}


class _ErrorCollector(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def check_email() -> tuple[bool, str, bool]:
    """
    Send a test digest through emailer.send_html to the sender's own address only.
    Returns (ok, error, credential_problem).
    """
    from src import emailer
    collector = _ErrorCollector()
    emailer_log = logging.getLogger("emailer")
    emailer_log.addHandler(collector)
    saved = {k: os.environ.get(k) for k in ("RECIPIENT_EMAIL", "RECIPIENT_EMAIL_2")}
    os.environ["RECIPIENT_EMAIL"] = os.getenv("GMAIL_ADDRESS", "")
    os.environ["RECIPIENT_EMAIL_2"] = ""
    try:
        html = emailer._build_html([], datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
        ok = emailer.send_html(_EMAIL_CHECK_SUBJECT, html)
    except Exception as exc:
        ok = False
        collector.messages.append(f"{type(exc).__name__}: {exc}")
    finally:
        emailer_log.removeHandler(collector)
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    error = "; ".join(collector.messages)
    credential = (not os.getenv("GMAIL_ADDRESS") or not os.getenv("GMAIL_APP_PASSWORD")
                  or "認證失敗" in error)
    return ok, error, (not ok and credential)


def _verify_sources(failed: list[str]) -> bool:
    sources = _load_config()["rss_sources"]
    now = {s["name"]: s for s in sources}
    try:
        before = {s["name"]: s for s in json.loads(_git("show", "HEAD:config.json"))["rss_sources"]}
    except Exception:
        before = now
    missing = sorted(set(before) - set(now))
    # A failing source counts as a regression only if this change could have caused it:
    # its config entry changed, or crawler code changed. Feeds that were already flaky
    # and untouched must not block an otherwise good fix.
    code_changed = bool(_git("diff", "--name-only", "HEAD", "--", "src", check=False).strip())
    errors = fetch_errors(sources)
    regressed = [n for n, e in errors.items()
                 if e and n not in failed and (code_changed or now[n] != before.get(n))]
    fixed = [n for n in failed if n in errors and not errors[n]]
    unfixed = [n for n in failed if n not in fixed]

    for n in fixed:
        print(f"FIXED     {n}")
    for n in unfixed:
        print(f"UNFIXED   {n}: {errors.get(n) or 'source missing from config.json'}")
    for n in regressed:
        print(f"REGRESSED {n}: {errors[n]}")
    for n in missing:
        print(f"REMOVED   {n} (sources must not be removed or renamed)")
    return bool(fixed) and not regressed and not missing


def verify(sources: list[str], email: bool) -> bool:
    """Final gate for a change; prints a report and returns pass/fail."""
    try:
        _load_config()
    except Exception as exc:
        print(f"FAIL config.json does not parse: {exc}")
        return False
    for py in sorted((ROOT / "src").glob("*.py")):
        try:
            py_compile.compile(str(py), doraise=True)
        except py_compile.PyCompileError as exc:
            print(f"FAIL {exc.msg}")
            return False

    ok = True
    if sources:
        ok = _verify_sources(sources) and ok
    if email:
        sent, error, _ = check_email()
        print("EMAIL     ok (test mail sent to sender)" if sent else f"EMAIL     failed: {error}")
        ok = sent and ok
    print("PASS" if ok else "FAIL")
    return ok


# ── Repair run ──────────────────────────────────────────────────────────────────

def _changed_files(workdir: Path) -> list[str]:
    entries = _git("status", "--porcelain", "-z", "-uall", cwd=workdir).split("\0")
    files, skip = [], False
    for e in entries:
        if skip or not e:
            skip = False
            continue
        files.append(e[3:])
        skip = e[0] == "R"  # rename entries carry the original path next
    return files


def _allowed(path: str) -> bool:
    return path == "config.json" or (path.startswith("src/") and path.endswith(".py"))


def _verify_args(sources: list[str], email: bool) -> list[str]:
    args = ["--verify"]
    if sources:
        args += ["--sources", *sources]
    if email:
        args.append("--email")
    return args


def _agent_env() -> dict:
    # os.environ already holds the .env values (claude_cli loads them), which the
    # agent's verify command needs for the email check; .env itself stays out of reach.
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    return env


def _run_agent(prompt: str, workdir: Path, timeout: int) -> str:
    cmd = [find_claude_exe(), "-p", "--model", _MODEL, "--permission-mode", "acceptEdits",
           "--no-session-persistence", "--output-format", "text",
           "--allowedTools", *_AGENT_TOOLS]
    r = subprocess.run(cmd, input=prompt, cwd=workdir, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout, env=_agent_env())
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout or "").strip() or f"exit code {r.returncode}")
    return r.stdout.strip()


def _commit_message(email: bool, report: str, verify_out: str) -> str:
    # Name only what verification confirmed, not every source the agent was given.
    fixed = [ln[len("FIXED"):].strip() for ln in verify_out.splitlines() if ln.startswith("FIXED ")]
    parts = []
    if fixed:
        parts.append("RSS source " + ", ".join(fixed))
    if email:
        parts.append("email sending")
    subject = "Self-heal: fix " + " and ".join(parts)
    if len(subject) > 72:
        subject = subject[:69] + "..."
    # The agent may answer in another language; only the REPORT: block is meant for git.
    body = report.rsplit("REPORT:", 1)[1].strip() if "REPORT:" in report else ""
    body = "\n".join(body.splitlines()[:3]) or "(agent gave no REPORT: block)"
    return (f"{subject}\n\n{body}\n\nVerification:\n{verify_out.strip()}\n\n"
            "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>")


def _notify(result: dict, issues: list[str]) -> None:
    from src import monitor
    titles = {"committed": "已修正並 commit", "no_change": "Agent 未修改（判斷非程式問題）",
              "rejected": "修正未通過驗證，已丟棄", "error": "執行失敗"}
    body = "\n".join([
        "=== 偵測到的問題 ===", *issues, "",
        f"=== 結果: {titles.get(result['status'], result['status'])} ===",
        f"commit: {result.get('commit') or '—'}", "",
        "=== Agent 報告 ===", result.get("report") or "—", "",
        "=== 驗證輸出 ===", result.get("verify") or "—",
    ])
    monitor._send_alert(
        subject=f"[News Worker 自我修正] {titles.get(result['status'], result['status'])}",
        body=body)


def run(outcome: dict, log_file: Path | None = None) -> dict | None:
    """Repair RSS source / email failures of a finished run; returns a result dict or None."""
    cfg = _load_config().get("self_heal", {})
    if not cfg.get("enabled", True):
        return None

    sources = [n for n, r in ((outcome.get("crawl_stats") or {}).get("sources") or {}).items()
               if not r.get("ok")]
    email = outcome.get("reason") == "email"
    if not sources and not email:
        return None

    # 1. Drop what fixed itself and what code cannot fix.
    issues: list[str] = []
    if sources:
        still = recheck_sources(sources)
        if len(still) < len(sources):
            logger.info("Self-heal: sources recovered on recheck: %s",
                        ", ".join(n for n in sources if n not in still))
        sources = [n for n in sources if n in still]
        issues += [f"- RSS source '{n}' fails: {still[n]}" for n in sources]
    if email:
        ok, error, credential = check_email()
        if ok:
            logger.info("Self-heal: email check passed on recheck; failure was transient")
            email = False
        elif credential:
            logger.warning("Self-heal: email failure is a credential problem (%s); needs a human", error)
            email = False
        else:
            issues.append(f"- Email sending fails: {error}")
    if not issues:
        return {"status": "no_action"}

    # 2. Agent works in a throwaway worktree; the allowed files must be clean here so
    #    the verified commit can be fast-forwarded without touching local work.
    if _git("status", "--porcelain", "--", "config.json", "src", check=False).strip():
        logger.warning("Self-heal skipped: config.json or src/ has uncommitted changes")
        return {"status": "skipped"}

    timeout = cfg.get("timeout_seconds", 900)
    log_tail = ""
    if log_file and Path(log_file).exists():
        log_tail = "\n".join(Path(log_file).read_text(encoding="utf-8", errors="replace")
                             .splitlines()[-cfg.get("log_lines", 80):])
    verify_args = _verify_args(sources, email)
    prompt = _PROMPT.format(
        issues="\n".join(issues), log=log_tail or "(none)",
        verify_cmd=" ".join(["python -m src.self_heal"]
                            + [a if a.startswith("--") else f'"{a}"' for a in verify_args]))

    workdir = Path(tempfile.mkdtemp(prefix="newsworker-heal-"))
    result: dict = {"status": "error", "issues": issues}
    try:
        _git("worktree", "add", "--detach", str(workdir), "HEAD")
        logger.info("Self-heal: agent %s starting on %d issue(s)", _MODEL, len(issues))
        result["report"] = _run_agent(prompt, workdir, timeout)
        logger.info("Self-heal: agent report:\n%s", result["report"])

        changed = _changed_files(workdir)
        if not changed:
            result["status"] = "no_change"
            return result
        result["changed"] = changed
        forbidden = [p for p in changed if not _allowed(p)]
        if forbidden:
            result["status"] = "rejected"
            result["verify"] = "Agent changed files outside config.json / src/*.py: " + ", ".join(forbidden)
            logger.warning("Self-heal: %s", result["verify"])
            return result

        # 3. Verify independently of the agent.
        v = subprocess.run([sys.executable, "-m", "src.self_heal", *verify_args],
                           cwd=workdir, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=600, env=_agent_env())
        result["verify"] = (v.stdout + v.stderr).strip()
        logger.info("Self-heal: verification (exit %d):\n%s", v.returncode, result["verify"])
        if v.returncode:
            result["status"] = "rejected"
            return result

        _git("add", "-A", cwd=workdir)
        _git("commit", "-m", _commit_message(email, result["report"], v.stdout),
             cwd=workdir)
        sha = _git("rev-parse", "HEAD", cwd=workdir).strip()
        result.update(status="committed", commit=sha)
        merged = subprocess.run(["git", "merge", "--ff-only", sha], cwd=ROOT,
                                capture_output=True, text=True)
        if merged.returncode:
            branch = f"self-heal/{datetime.now().strftime('%Y%m%d-%H%M')}"
            _git("branch", branch, sha)
            result["branch"] = branch
            logger.warning("Self-heal: fast-forward failed, fix kept on branch %s", branch)
        else:
            logger.info("Self-heal: committed %s", sha[:10])
        return result
    except Exception as exc:
        result["verify"] = result.get("verify") or f"{type(exc).__name__}: {exc}"
        logger.error("Self-heal failed: %s", exc)
        return result
    finally:
        _git("worktree", "remove", "--force", str(workdir), check=False)
        shutil.rmtree(workdir, ignore_errors=True)
        _git("worktree", "prune", check=False)
        if result.get("report") is not None or result["status"] == "error":
            try:
                _notify(result, issues)
            except Exception as exc:
                logger.error("Self-heal notification failed: %s", exc)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Verify a self-heal fix, or probe a URL")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify", action="store_true")
    mode.add_argument("--probe", metavar="URL")
    parser.add_argument("--sources", nargs="+", default=[])
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args()
    if args.probe:
        probe(args.probe)
        return
    sys.exit(0 if verify(args.sources, args.email) else 1)


if __name__ == "__main__":
    main()
