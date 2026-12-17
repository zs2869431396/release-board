"""Local Git history, T3 session metadata and read-only Azure VM metadata."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from itertools import batched
from pathlib import Path
from urllib.parse import urlsplit


def now():
    return datetime.now().astimezone().isoformat()


class ScanError(Exception):
    pass


def run(args, timeout=8):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
               GCM_INTERACTIVE="never", AZURE_CORE_COLLECT_TELEMETRY="no",
               AZURE_LOGGING_ENABLE_LOG_FILE="no", PYTHONIOENCODING="utf-8")
    # A host launched from a Git hook may have exported a different repository.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        env.pop(key, None)
    try:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            try:
                data, err = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # az.cmd and Git can own child processes that keep the pipes open.
                if os.name == "nt" and process.poll() is None:
                    try:
                        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                                       capture_output=True, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW)
                    finally:
                        process.kill()
                else:
                    process.kill()
                raise ScanError("超时") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise ScanError("无法启动或执行命令") from exc
    if process.returncode:
        if b"AuthorizationFailed" in err or b"Forbidden" in err:
            raise ScanError("权限不足")
        if b"az login" in err:
            raise ScanError("请先登录 Azure CLI")
        raise ScanError(f"退出码 {process.returncode}")
    return data.decode("utf-8", errors="replace").strip("\r\n")


def git(config, *args, timeout=8):
    return run(["git", "-C", config["repoPath"], *args], timeout)


def repository(repo_path):
    """Canonical checkout and common Git directory (shared by linked worktrees)."""
    if not isinstance(repo_path, (str, Path)) or not str(repo_path).strip():
        raise ValueError("需要本机 Git 仓库路径。")
    path = Path(repo_path).resolve()
    if not path.is_dir():
        raise ValueError("仓库目录不存在。")
    try:
        root, common = git({"repoPath": str(path)}, "rev-parse", "--path-format=absolute",
                           "--show-toplevel", "--git-common-dir").splitlines()
    except (ScanError, ValueError) as exc:
        raise ValueError("路径不在有效的 Git 工作区内。") from exc
    return Path(root).resolve(), Path(common).resolve()


def safe(value):
    """Plain one-line text for chat and Markdown. Do not export credentials or embeds."""
    text = " ".join(str(value or "").split())
    if re.search(r"(?i)(?:rbdev_[A-Za-z0-9_-]{43}|rb-sync://\S+|bearer\s+\S+|(?:password|token|secret|api[-_ ]?key|sig|密码|密钥)['\"]?\s*[:=：]\s*\S+"
                 r"|(?:sk|gh[pousr]|github[_]pat)[_-][\w-]{12,}|(?:AK|AS)IA[A-Z0-9]{12,}"
                 r"|://[^\s/]+:[^\s/]+@|BEGIN .*PRIVATE\s+KEY)", text):
        return "（已隐藏敏感内容）"
    return text.replace("<", "＜").replace(">", "＞").replace("![", "！[").replace("[[", "［［")


def safe_session_text(value):
    """Keep Git branch slashes and public links, but redact local paths and credentials."""
    text = safe(value)
    if re.search(r"(?i)(?:[a-z]:(?:\\|/(?!/))|\\|file:/{1,3}|://[^\s/]+@|"
                 r"(?:^|[\s\"'=(\[：:`])(?:~|\.{1,2})?/(?!/)|(?:^|\s)//\S|"
                 r"(?:authorization|access[_-]?key|passwd|pwd|credential|signature)['\"]?\s*[:=：]\s*\S+|"
                 r"[\x00-\x1f\ud800-\udfff])", text):
        return "（已隐藏敏感内容）"
    return text


def _origin(url):
    # Compare only repository endpoints. Never store or log the URL or its userinfo.
    url = url.strip()
    if "://" not in url:
        scp = re.fullmatch(r"(?:[^/]+@)?([^/:\s]+):(.+)", url)
        if not scp or len(scp[1]) == 1:
            return None
        url = f"ssh://{scp[1]}/{scp[2]}"
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.scheme not in ("git", "ssh", "https", "http"):
        return None
    path = parsed.path.strip("/").lower().removesuffix(".git")
    if not path:
        return None
    port = parsed.port
    default = {"ssh": 22, "https": 443, "http": 80, "git": 9418}[parsed.scheme]
    return parsed.hostname.lower(), None if port == default else port, path


@lru_cache(maxsize=256)
def _common_directory(path, marker_stamp):
    # Invalidate when a checkout is replaced or a linked worktree is repointed.
    config = {"repoPath": str(path)}
    try:
        common = git(config, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=2)
    except ScanError:
        common = ""
    if not Path(common).is_absolute():
        common = git(config, "rev-parse", "--git-common-dir", timeout=2)
    return (path / common).resolve()


@lru_cache(maxsize=256)
def _checkout_origin(path, common, config_stamp):
    try:
        return _origin(git({"repoPath": str(path)}, "config", "--get", "remote.origin.url", timeout=2))
    except (ScanError, ValueError):
        return None


def _git_identity(path):
    try:
        # Locate the closest checkout even if T3 was opened at a subdirectory.
        for folder in (path, *path.parents):
            marker = folder / ".git"
            if marker.exists():
                meta = marker.stat()
                stamp = (meta.st_ino, meta.st_mtime_ns if marker.is_file() else None)
                common = _common_directory(folder, stamp)
                config = (common / "config").stat()
                return common, _checkout_origin(folder, common, (config.st_ino, config.st_mtime_ns))
    except (ScanError, OSError, ValueError, RuntimeError):
        pass
    return None, None


def repo_fingerprint(repo_path):
    """Hash only the protocol-independent origin identity. Local remotes stay private."""
    if not repo_path or not Path(repo_path).is_dir():
        return ""
    _, origin = _git_identity(Path(repo_path).resolve())
    if not origin:
        return ""
    host, port, path = origin
    endpoint = host + (f":{port}" if port else "") + "/" + path
    return hashlib.sha256(endpoint.encode()).hexdigest()


def t3_directory(userdata_dir=None):
    return Path(userdata_dir or os.environ.get("T3_USERDATA_DIR") or Path.home() / ".t3" / "userdata")


@lru_cache(maxsize=256)
def _discovered_checkout(folder, git_stamps):
    return detect_project(folder)


def discover_t3_projects(userdata_dir=None):
    """Read the projection only. Close SQLite before probing any checkout."""
    try:
        path = t3_directory(userdata_dir) / "statev2.sqlite"
        if not path.is_file():
            return []
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
            columns = {r[1] for r in db.execute("PRAGMA table_info(projection_projects)")}
            label = next((k for k in ("name", "title", "display_name") if k in columns), "NULL")
            rows = db.execute(f"SELECT workspace_root, {label} FROM projection_projects WHERE deleted_at IS NULL").fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return []

    def probe(row):
        folder, name = row
        try:
            if not isinstance(folder, str) or not Path(folder).is_absolute() or not Path(folder).is_dir():
                return None
            repo = Path(folder).resolve()
            common, _ = _git_identity(repo)
            if common:
                # Cache local branch probing across unrelated T3 WAL writes.
                stamps = []
                for path in (repo / ".git", repo / ".git/HEAD", common / "config", common / "packed-refs",
                             common / "refs/heads", common / "refs/remotes/origin"):
                    try:
                        stamps.append(path.stat().st_mtime_ns)
                    except OSError:
                        stamps.append(None)
                project = _discovered_checkout(repo, tuple(stamps)).copy()
            else:
                project = dict(name=repo.name, repoPath=str(repo), repoFingerprint="",
                               qaBranch="origin/qa", mainBranch="origin/main")
            if isinstance(name, str) and name.strip():
                project["name"] = name.strip()
            return {key: project[key] for key in ("name", "repoPath", "repoFingerprint", "qaBranch", "mainBranch")}
        except (ValueError, ScanError, OSError, RuntimeError):
            return None

    found = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for project in pool.map(probe, rows):
            if project:
                found.setdefault(Path(project["repoPath"]), project)
    return list(found.values())


def _matching_t3_projects(db, repo):
    roots = defaultdict(list)
    for key, root in db.execute("SELECT project_id, workspace_root FROM projection_projects WHERE deleted_at IS NULL"):
        try:
            if isinstance(root, str) and root.strip() and Path(root).is_dir():
                roots[Path(root).resolve()].append(key)
        except (OSError, RuntimeError, ValueError):
            continue
    # Path equality on Windows is case insensitive. Exact-only lookups need no Git process.
    matches = roots.pop(repo, [])
    if roots:
        with ThreadPoolExecutor(max_workers=8) as pool:
            identity = pool.map(_git_identity, [repo, *roots])
            common, origin = next(identity)
            for keys, (other, remote) in zip(roots.values(), identity):
                if (common and common == other) or (origin and origin == remote):
                    matches.extend(keys)
    return matches


def _t3_agent(provider, selection):
    selection = selection if isinstance(selection, dict) else {}
    for value in (provider, selection.get("instanceId"), selection.get("model")):
        if not isinstance(value, str):
            continue
        name = value.strip().lower()
        for label in ("Antigravity", "Codex", "Claude", "Cursor", "OpenCode", "Pi"):
            if name.startswith(label.lower()):
                return label
        if "codex" in name:
            return "Codex"
    return "T3 Code"


def _t3_child(key, lineage):
    if key.startswith("thread:delegated-task:"):
        return True
    if isinstance(lineage, dict):
        if any(lineage.get(k) for k in ("parentThreadId", "parentRunId", "parentId", "delegatedTaskId")):
            return True
        lineage = lineage.get("kind") or lineage.get("type")
    return isinstance(lineage, str) and lineage.lower().startswith(("child", "delegat", "subagent"))


def _t3_timestamp(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
    when = datetime.fromisoformat(value)
    return when.astimezone(timezone.utc) if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _thread_batches(db, table, projects, fields, limit):
    # Sort only IDs and times. Reading the JSON and looking up the latest run for
    # the entire thread history is expensive even when only 25 rows are visible.
    where = f"t.deleted_at IS NULL AND t.project_id IN ({','.join('?' for _ in projects)})"
    if "updated_at" not in fields:
        yield where, projects
        return
    ids = db.execute(f"""SELECT t.thread_id FROM {table} t WHERE {where}
                         ORDER BY julianday(t.updated_at) DESC, t.updated_at DESC, t.thread_id""", projects)
    for batch in batched(ids, min(100, max(limit, 25))):
        yield f"{where} AND t.thread_id IN ({','.join('?' for _ in batch)})", [*projects, *(row[0] for row in batch)]


def _t3_threads(db, projects, limit):
    # Older clients have only projection_threads and no payload or runs projection.
    def columns(table):
        return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}

    table = "orchestration_v2_projection_threads"
    fields = columns(table)
    if not fields:
        table = "projection_threads"
        fields = columns(table)
    names = ("title", "branch", "default_provider", "archived_at", "updated_at", "payload_json")
    projection = ", ".join(f"t.{name}" if name in fields else "NULL" for name in names)
    runs = "orchestration_v2_projection_runs"
    status = "NULL"
    if {"thread_id", "ordinal", "status"} <= columns(runs):
        status = f"(SELECT status FROM {runs} r WHERE r.thread_id=t.thread_id ORDER BY ordinal DESC LIMIT 1)"
    query = f"SELECT t.thread_id, {projection}, {status} FROM {table} t WHERE "
    result = []
    for condition, params in _thread_batches(db, table, projects, fields, limit):
        result.extend(_t3_metadata(db.execute(query + condition, params)))
        if len(result) >= limit:
            break
    return sorted(result, key=lambda row: row["updatedAt"], reverse=True)[:limit]


def _t3_metadata(rows):
    for key, title, branch, provider, archived, updated, raw, run in rows:
        if not isinstance(key, str) or not key or len(key) > 1024 or safe_session_text(key) != key:
            continue
        try:
            data = json.loads(raw) if raw else {}
        except (ValueError, TypeError, RecursionError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        if _t3_child(key, data.get("lineage")) and run not in ("starting", "running"):
            continue
        if run in ("running", "starting", "in_progress"):
            status = "进行中"
        elif run == "failed":
            status = "出错"
        elif archived or data.get("archivedAt"):
            status = "已归档"
        elif data.get("settledAt"):
            status = "已完结"
        else:
            status = "待继续"
        try:
            when = _t3_timestamp(updated or data.get("updatedAt"))
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        title = title or data.get("title")
        branch = branch or data.get("branch")
        label = safe_session_text(title)[:200] if isinstance(title, str) else ""
        yield dict(sessionId=key, sessionTitle=label or "未命名会话",
                   agent=_t3_agent(provider or data.get("defaultProvider"), data.get("modelSelection")),
                   branch=safe_session_text(branch)[:512] if isinstance(branch, str) else "",
                   status=status, updatedAt=when.isoformat())


def scan_t3_sessions(repo_path, *, limit=25, userdata_dir=None):
    """Read optional local T3 projections. Never open a database for writing or read message tables."""
    if not repo_path or not str(repo_path).strip() or limit <= 0:
        return []
    try:
        repo = Path(repo_path).resolve()
        db_path = t3_directory(userdata_dir) / "statev2.sqlite"
        if not repo.is_dir() or not db_path.is_file():
            return []
        uri = db_path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("PRAGMA busy_timeout = 25")
            projects = _matching_t3_projects(db, repo)
            if not projects:
                return []
            return _t3_threads(db, projects, limit)
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        return []


def project_id(name):
    return re.sub("[^a-z0-9]+", "-", name.lower()).strip("-") or "project"


def detect_project(repo_path):
    root, _ = repository(repo_path)
    project = dict(repoPath=str(root), name=root.name, id=project_id(root.name),
                   alwaysMineBranches=[], cutoffDate=None, obsidianMemoPath=None,
                   obsidianRequirementsPath=None, azure=None)
    refs = set(git(project, "for-each-ref", "--format=%(refname:strip=2)",
                   "refs/remotes/origin/", "refs/heads/").splitlines())

    def preferred(*names):
        return next((ref for name in names for ref in ("origin/" + name, name) if ref in refs), None)

    qa = preferred("qa", "develop", "main", "master")
    if not qa:
        qa = git(project, "branch", "--show-current") or "HEAD"
    main = preferred("main", "master") or qa
    try:
        author = git(project, "config", "--get", "user.name").strip()
    except ScanError:
        author = ""
    return dict(project, qaBranch=qa, mainBranch=main, repoFingerprint=repo_fingerprint(root),
                ownerAuthors=[author] if author else [])


def sha(value):
    return value.lower() if isinstance(value, str) and re.fullmatch("[a-fA-F0-9]{7,64}", value) else ""


def query_vms(rg, name, timeout, *, mode="full"):
    cli = shutil.which("az")
    if not cli:
        raise ScanError("找不到 Azure CLI")
    if not all(re.fullmatch(r"[\w.-]+", x) for x in (rg, name or "preview")):
        raise ScanError("资源名称无效")
    # Project the allowlist in Azure CLI so arbitrary tags never reach state or logs.
    fields = ("{name:name, sourceSha:tags.sourceSha, state:tags.state, "
              "leaseOwner:tags.leaseOwner, powerState:powerState}")
    if mode == "power":
        fields = fields.replace("powerState:powerState", "powerState:instanceView.statuses"
                                "[?starts_with(code, 'PowerState/')].displayStatus | [0]")
        args = ["get-instance-view", "-g", rg, "-n", name, "--query", fields]
    elif name:
        args = ["show", "-g", rg, "-n", name, "--query", fields]
    else:
        args = ["list", "-g", rg, "--query", "[]." + fields]
        if mode == "full":
            args.insert(1, "-d")
    result = json.loads(run([cli, "vm", *args, "--only-show-errors", "-o", "json"], timeout))
    rows = [result] if name else result
    if not isinstance(rows, list) or any(not isinstance(r, dict) or not r.get("name") for r in rows):
        raise ScanError("返回的 VM 数据异常")
    for vm in rows:
        vm.update(resourceGroup=rg, observedAt=now(), cached=False, sourceSha=sha(vm.get("sourceSha")))
    return rows


def scan_azure(cfg, old, enabled):
    result = {"qa": {}, "prod": {}, "previews": []}
    warnings = []
    jobs = [(k, cfg[k]["resourceGroup"], cfg[k]["name"]) for k in ("qa", "prod")]
    jobs.extend(("previews", rg, None) for rg in cfg["previewGroups"])
    timeout = cfg.get("timeoutSeconds", 16)
    cached_vms = [old.get("qa", {}), old.get("prod", {}), *old.get("previews", [])]
    if old.get("previews") and not any(vm.get("cached") or vm.get("powerCached") for vm in cached_vms):
        # Bound a normal refresh. Give a cold start or a retry after stale data
        # the full timeout so a slow provider can recover on the next pass.
        timeout = min(8, timeout)
    with ThreadPoolExecutor(max_workers=len(jobs) + 6) as pool:
        # With known VMs, overlap live instance-view reads with fresh discovery.
        # The cold path (list -d) serializes network detail calls inside az.
        power, tasks = {}, []
        for key, rg, name in jobs:
            future = None
            if enabled:
                known = [v["name"] for v in old.get("previews", []) if v["resourceGroup"] == rg]
                if key == "previews" and known:
                    for vm_name in known:
                        power[rg, vm_name] = pool.submit(query_vms, rg, vm_name, timeout, mode="power")
                    future = pool.submit(query_vms, rg, None, timeout, mode="tags")
                else:
                    future = pool.submit(query_vms, rg, name, timeout)
            tasks.append((key, rg, future))
        for key, rg, future in tasks:
            rows = None
            if future:
                try:
                    rows = future.result()
                except (ScanError, ValueError) as exc:
                    reason = str(exc) if isinstance(exc, ScanError) else "返回数据无法解析"
                    warnings.append(f"{rg} 查询失败（{reason}），有缓存时沿用上次结果。")
            if rows is None:
                previous = old.get(key, []) if key == "previews" else [old.get(key)]
                rows = [dict(v, cached=True) for v in previous if v and v["resourceGroup"] == rg]
            if key != "previews":
                result[key] = rows[0] if rows else {}
                continue
            for vm in rows:
                prefix = cfg["previewPrefix"].lower()
                if not vm["name"].lower().startswith(prefix):
                    continue
                slot = vm["name"][len(prefix):].upper()
                if slot:
                    if not vm.get("cached") and not vm.get("powerState"):
                        task = power.get((rg, vm["name"]))
                        try:
                            detail = task.result() if task else query_vms(rg, vm["name"], 6, mode="power")
                            vm["powerState"] = detail[0]["powerState"]
                            if not vm["powerState"]:
                                raise ScanError("缺少电源状态")
                        except (ScanError, ValueError, KeyError, IndexError):
                            cached = next((v for v in old.get("previews", []) if v["resourceGroup"] == rg
                                           and v["name"] == vm["name"]), {})
                            if cached.get("powerState"):
                                vm.update(powerState=cached["powerState"], powerCached=True,
                                          powerObservedAt=cached.get("powerObservedAt", cached.get("observedAt")))
                            warnings.append(f"Preview {slot} 电源状态查询失败，有缓存时沿用上次结果。")
                    result[key].append(dict(vm, slot=slot))
    result["previews"].sort(key=lambda vm: vm["slot"])
    return result, warnings


def tip(config, ref):
    value = git(config, "log", "-1", "--format=%H%x1f%cs%x1f%s", "--end-of-options", ref, "--")
    return dict(zip(("sha", "date", "subject"), value.split("\x1f", 2), strict=True))


def branch_tip(config, name):
    if name == "HEAD" or name.startswith("refs/heads/"):
        return dict(tip(config, name), ref=name)
    name = name.removeprefix("refs/remotes/")
    if "/" in name:
        try:
            return dict(tip(config, "refs/remotes/" + name), ref=name)
        except ScanError:
            # A local branch may itself contain slashes, e.g. release/stable.
            if not name.startswith("origin/"):
                try:
                    return dict(tip(config, "refs/heads/" + name), ref=name)
                except ScanError:
                    name = name.split("/", 1)[1]
            else:
                name = local_name(name)
    return dict(tip(config, "refs/heads/" + name), ref=name)


def history(config, *revs):
    """Read the DAG once, including parents for range arithmetic and PR grouping."""
    data = git(config, "log", "--topo-order", "--format=%H%x1f%P%x1f%cs%x1f%an%x1f%s", *revs)
    commits = {}
    for row in data.split("\n") if data else []:
        oid, parents, date, author, subject = row.split("\x1f", 4)
        commits[oid] = dict(sha=oid, parents=parents.split(), date=date, author=author, subject=subject)
    return commits


def ancestors(graph, start):
    stack, found = [start], set()
    while stack:
        oid = stack.pop()
        if oid in graph and oid not in found:
            found.add(oid)
            stack.extend(graph[oid]["parents"])
    return found


def public(commit):
    return {key: commit[key] for key in ("sha", "date", "author", "subject")}


def qa_evidence(config, qa_sha):
    data = git(config, "log", "--format=%H%x1f%s%x1f%b%x00", qa_sha)
    subjects, ports, ids, by_subject = Counter(), {}, set(), {}
    for record in data.split("\x00"):
        if not record.strip("\r\n"):
            continue
        oid, subject, body = record.strip("\r\n").split("\x1f", 2)
        ids.add(oid)
        if subject:
            subjects[subject] += 1
            by_subject.setdefault(subject, oid)
        # A squash/port can rename every subject. Require explicit attribution,
        # not merely a SHA mentioned by a review, revert or diagnostic message.
        for line in (subject + "\n" + body).splitlines():
            match = re.search(r"(?i)\b(?:port(?:ed)?|cherry[- ]pick(?:ed)?)\b.*?\bfrom\b(.*)", line)
            if match:
                for prefix in re.findall(r"\b[0-9a-f]{7,64}\b", match[1].lower()):
                    ports.setdefault(prefix, oid)
    return subjects, ports, ids, by_subject


def local_name(ref):
    return ref.removeprefix("origin/")


def merge_source(subject):
    """Only an explicit merge subject identifies a branch by name."""
    pr = re.fullmatch(r"Merge pull request #\d+ from [^/]+/(\S+)", subject)
    if pr:
        return pr[1]
    branch = re.match(r"Merge (?:remote-tracking )?branch '([^']+)'(?: |$)", subject)
    return local_name(branch[1]) if branch else None


def scan_branches(config, qa_sha, annotated, previous):
    qa_subjects, ports, qa_ids, by_subject = qa_evidence(config, qa_sha)

    def port_target(oid):
        return next((target for prefix, target in ports.items() if oid.startswith(prefix)), None)

    def replay_target(oid, commits):
        # Use the same all-subjects rule for live refs and complete cached ranges.
        subjects = Counter(c["subject"] for c in commits if not port_target(c["sha"]))
        if subjects <= qa_subjects:
            return port_target(oid) or by_subject.get(commits[0]["subject"])
        return None

    refs = git(config, "for-each-ref", "--sort=-committerdate",
               "--format=%(objectname) %(committerdate:short) %(refname)",
               "refs/heads/", "refs/remotes/")
    names = defaultdict(list)
    mine = set(config.get("alwaysMineBranches", []))
    bases = {local_name(r.removeprefix("refs/heads/").removeprefix("refs/remotes/"))
             for r in (config.get("qaBranch", "origin/qa"), config.get("mainBranch", "origin/main"))}
    cutoff = config.get("cutoffDate") or ""
    remote_refs = set()
    # Persist the corresponding QA commit, including after a source ref is deleted.
    # A missing ref alone is never evidence of a merge.
    merged = {key: oid for key, oid in previous.get("mergedBranches", {}).items() if oid in qa_ids}
    for group in ("myUnmergedBranches", "teamUnmergedBranches"):
        for branch in previous.get(group, []):
            oid = branch["sha"]
            target = oid if oid in qa_ids else port_target(oid)
            commits = branch.get("commits", [])
            if not target and commits and len(commits) == branch["aheadCount"]:
                target = replay_target(oid, commits)
            if target:
                for alias in branch["refs"]:
                    merged[alias] = target
    for row in refs.splitlines():
        oid, date, ref = row.split(" ", 2)
        remote = ref.startswith("refs/remotes/")
        ref = ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
        if remote:
            remote_refs.add(ref)
        if local_name(ref) in bases or ref.endswith("/HEAD"):
            continue
        bare = local_name(ref)
        if date >= cutoff or {bare, "origin/" + bare} & (annotated | mine):
            if oid in qa_ids:
                merged[ref] = oid
            else:
                merged.pop(ref, None)
                names[oid].append(ref)
    if not names:
        return [], [], {}, merged
    graph = history(config, *names, "^" + qa_sha)
    reaches = {oid: ancestors(graph, oid) for oid in names}
    owners = {a.casefold() for a in config.get("ownerAuthors", [])}
    temporary_prefixes = tuple(config.get("temporaryBranchPrefixes", []))
    candidates, integrated = [], {}
    for oid, aliases in names.items():
        # Clean names win. For matching local/remote names use the local spelling.
        remote = {local_name(r) for r in aliases if r in remote_refs}
        aliases.sort(key=lambda r: (local_name(r).startswith(temporary_prefixes), local_name(r) not in remote,
                                    r.startswith("origin/"), r))
        key = aliases[0]
        tip_commit = graph[oid]
        ids = reaches[oid]
        unique = [graph[h] for h in graph if h in ids]
        target = replay_target(oid, unique)
        if target:
            integrated[oid] = key
            merged.update(dict.fromkeys(aliases, target))
            continue
        own = (tip_commit["author"].casefold() in owners or
               any(r in mine or local_name(r) in mine for r in aliases))
        branch = dict(key=key, refs=aliases, sha=oid, date=tip_commit["date"], aheadCount=len(ids),
                      author=tip_commit["author"], latestSubject=tip_commit["subject"],
                      isRemote=bool(remote), isLocal=any(r not in remote_refs for r in aliases),
                      commits=[public(c) for c in unique[:10]], matchedPreviews=[], includedBranches=[])
        candidates.append((branch, own, Counter(c["subject"] for c in unique)))

    kept = []
    for branch, own, subjects in sorted(candidates, key=lambda c: -c[0]["aheadCount"]):
        key = branch["key"]
        temporary = local_name(key).startswith(temporary_prefixes)
        for target, target_owner, target_subjects in kept:
            # Keep explicit decisions and unrelated teammates' branches visible.
            if not temporary and (key in annotated or own != target_owner):
                continue
            contained = branch["sha"] in reaches[target["sha"]]
            replayed = (temporary and own == target_owner and subjects < target_subjects
                        and bool(reaches[branch["sha"]] & reaches[target["sha"]]))
            if contained or replayed:
                if not temporary:
                    target["includedBranches"].append(key)
                break
        else:
            kept.append((branch, own, subjects))
    ordered = sorted(kept, key=lambda item: item[0]["date"], reverse=True)
    return ([b for b, own, _ in ordered if own],
            [b for b, own, _ in ordered if not own and (b["isRemote"] or not config.get("azure"))],
            integrated, merged)


def match_previews(config, azure, branches, integrated, warnings):
    def match(vm):
        vm.update(branch=None, lag=None, integrated=False, matches=[])
        deployed = vm["sourceSha"]
        if not deployed:
            return None
        try:
            refs = git(config, "for-each-ref", "--contains=" + deployed, "--format=%(refname)",
                       "refs/heads/", "refs/remotes/")
            refs = {r.removeprefix("refs/heads/").removeprefix("refs/remotes/") for r in refs.splitlines()}
            for branch in branches:
                if not refs.intersection(branch["refs"]):
                    continue
                lag = int(git(config, "rev-list", "--count", deployed + ".." + branch["sha"]))
                vm["matches"].append(dict(branch=branch["key"], lag=lag))
            if vm["matches"]:
                vm.update(min(vm["matches"], key=lambda m: m["lag"]))
            else:
                for oid, key in integrated.items():
                    if oid.startswith(deployed):
                        vm.update(branch=key, integrated=True)
        except ScanError:
            return f"Preview {vm['slot']} 的提交无法在本地核实。"
        return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        warnings.extend(w for w in pool.map(match, azure["previews"]) if w)
    by_key = {branch["key"]: branch for branch in branches}
    for vm in azure["previews"]:
        for item in vm["matches"]:
            by_key[item["branch"]]["matchedPreviews"].append(
                dict(slot=vm["slot"], lag=item["lag"], cached=vm["cached"]))


def prod_items(config, prod_sha, qa_sha):
    graph = history(config, prod_sha + ".." + qa_sha)
    owners = {a.casefold() for a in config.get("ownerAuthors", [])}
    prs = {}
    # PRs may live on a side of a later back-merge. Partition by the unique
    # ancestry of the merged head, not by the first-parent chain of today's QA.
    for oid, c in reversed(graph.items()):
        match = re.match(r"Merge pull request #(\d+)\b", c["subject"])
        if not match or len(c["parents"]) < 2:
            continue
        base, head = c["parents"][:2]
        for member in {oid} | (ancestors(graph, head) - ancestors(graph, base)):
            prs.setdefault(member, (match[1], c))
    items = {}
    for oid, c in graph.items():
        number, lead = prs.get(oid, (None, c))
        key = "pr" + number if number else "commit-" + oid[:12]
        title = lead["subject"]
        owner = "me" if lead["author"].casefold() in owners else "team"
        item = items.setdefault(key, dict(key=key, title=title, owner=owner, author=lead["author"],
                                          date=c["date"], sha=lead["sha"], prs=[], commits=[]))
        if number and number not in item["prs"]:
            item["prs"].append(number)
        item["commits"].append(public(c))
    for item in items.values():
        item["prs"].sort(key=int)
        item["count"] = len(item["commits"])
    return list(items.values()), len(graph)


def scan(config, previous, annotated, *, fetch=True, include_azure=True):
    warnings = []
    old = previous.get("azure", {})
    cfg = config.get("azure")
    qa_ref = config.get("qaBranch", "origin/qa")
    main_ref = config.get("mainBranch", "origin/main")
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(scan_azure, cfg, old, include_azure) if cfg else None
        if fetch:
            try:
                git(config, "fetch", "--all", "--prune", timeout=6 if previous.get("fetched") else 12)
            except ScanError as exc:
                warnings.append(f"Git 获取远端失败（{exc}），使用本地引用。")
        try:
            qa = branch_tip(config, qa_ref)
            mine, team, integrated, merged = scan_branches(config, qa["sha"], annotated, previous)
        except (ScanError, ValueError) as exc:
            if not cfg and not previous.get("qa", {}).get("sha"):
                # An unborn local branch is a valid starting point for a new board.
                try:
                    unborn = (git(config, "branch", "--show-current") == qa_ref
                              and not git(config, "for-each-ref", "--count=1", "refs/heads/", "refs/remotes/"))
                except ScanError:
                    unborn = False
                if unborn:
                    warnings.append("仓库尚无提交。创建首个提交后，请刷新看板。")
                    return dict(syncedAt=now(), qa={"ref": qa_ref}, main={"ref": main_ref}, prod={},
                                azure={"qa": {}, "prod": {}, "previews": []}, warnings=warnings,
                                fetched=False, azureRequested=False, myUnmergedBranches=[], teamUnmergedBranches=[],
                                mergedBranches={}, prodItems=[], prodRawCount=None)
            # Missing QA must never turn a failed scan into an empty/merged board.
            raise ScanError(f"无法读取仓库或 {qa_ref}，原有看板已保留。") from exc
        try:
            main = qa if main_ref == qa_ref else branch_tip(config, main_ref)
        except ScanError:
            main = {}
            warnings.append(f"未找到 {main_ref}。")
        azure = {"qa": {}, "prod": {}, "previews": []}
        if future:
            azure, issues = future.result()
            warnings.extend(issues)
    if cfg:
        match_previews(config, azure, mine + team, integrated, warnings)
        prod_sha = azure["prod"].get("sourceSha") or cfg.get("prodFallbackSha", "")
        fallback = not azure["prod"].get("sourceSha")
        if fallback and prod_sha:
            warnings.append(f"正式机版本不可用，暂按基准 {prod_sha[:9]} 计算。")
        prod = {"sha": prod_sha, "date": None, "fallback": fallback}
    else:
        prod = dict(main, fallback=False)
    qa_vm = azure["qa"]
    if qa_vm.get("sourceSha"):
        try:
            qa_vm["date"] = (qa if qa_vm["sourceSha"] == qa["sha"] else
                             tip(config, qa_vm["sourceSha"]))["date"]
        except ScanError:
            qa_vm["date"] = None
    try:
        if not sha(prod.get("sha")):
            raise ScanError("正式机 SHA 无效")
        if cfg:
            prod.update(tip(config, prod_sha))
            if not prod["fallback"]:
                azure["prod"]["date"] = prod["date"]
        items, count = ([], 0) if prod["sha"] == qa["sha"] else prod_items(config, prod["sha"], qa["sha"])
        # If a PR was already merged when tracking began, its pending merge
        # commit is still a durable link after the next production release.
        tracked = {local_name(key) for key in annotated}
        for item in items:
            for commit in item["commits"]:
                source = merge_source(commit["subject"])
                if source in tracked:
                    merged.setdefault(source, commit["sha"])
    except ScanError:
        warnings.append("本地缺少正式版本或差异历史，待上正式清单暂不可用。")
        items, count = [], None
    return dict(syncedAt=now(), qa=qa, main=main, prod=prod, azure=azure, warnings=warnings,
                fetched=fetch and not any(w.startswith("Git ") for w in warnings),
                azureRequested=bool(cfg) and include_azure, myUnmergedBranches=mine, teamUnmergedBranches=team,
                mergedBranches=merged, prodItems=items, prodRawCount=count)
