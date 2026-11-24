#!/usr/bin/env python3
"""claude-xray: live X-ray of a Claude Code session.

Reads the session transcript Claude Code writes to ~/.claude/projects/ and
shows, refreshing every second:
  - context size of the main conversation (and peak, compactions)
  - subagents: launched / running / finished, with their own context size
      focus mode (f): follow one subagent live, tail -f style
      brief vs result (b): what the parent asked, what came back, and whether it was used
  - skills: invoked (Skill tool or /command), available count, newly added
  - a feed of the latest tool calls (main thread and subagents)

Read-only: it never writes to Claude's files.

Usage:
  claude-xray                 # pick a session from a list (Textual UI)
  claude-xray --latest        # follow the newest session, switching after /clear
  claude-xray --all           # follow the newest session in any project
  claude-xray --session ID    # follow a specific session id
  claude-xray --once          # print one snapshot and exit
  claude-xray --limit 1000000 # context window size used for the % bar (default: from the model)
"""
import argparse, hashlib, json, os, re, shutil, sys, time
from datetime import datetime, timezone
from pathlib import Path

PROJECTS = Path.home() / ".claude" / "projects"
CODEX_SESSIONS = Path.home() / ".codex" / "sessions"
CURSOR_PROJECTS = Path.home() / ".cursor" / "projects"
AGY_BRAINS = [Path.home() / ".gemini" / "antigravity" / "brain",
              Path.home() / ".gemini" / "antigravity-cli" / "brain"]
AGY_HISTORY = Path.home() / ".gemini" / "antigravity-cli" / "history.jsonl"
AGY_GLOB = "*/.system_generated/logs/transcript.jsonl"
AGENT_COLORS = {"claude": "cyan", "codex": "green", "cursor": "blue", "agy": "yellow"}

_CWD_CACHE = {}

def same_dir(a, b):
    """Exact directory match (resolved), like Claude Code's per-cwd project folders."""
    if not a or not b:
        return False
    try:
        return Path(a).resolve() == Path(b).resolve()
    except Exception:
        return str(a).rstrip("/") == str(b).rstrip("/")

def _under(path, root):
    try:
        Path(path).relative_to(root)
        return True
    except ValueError:
        return False

def detect_agent_type(path):
    """Agent from the transcript's root folder (not substrings, which project names can contain)."""
    p = Path(path).expanduser()
    if _under(p, CODEX_SESSIONS):
        return "codex"
    if _under(p, CURSOR_PROJECTS):
        return "cursor"
    if any(_under(p, b) for b in AGY_BRAINS):
        return "agy"
    if _under(p, PROJECTS):
        return "claude"
    # an explicit path outside the known roots: sniff the file name / layout
    if p.name.startswith("rollout-"):
        return "codex"
    if p.name == "transcript.jsonl" and p.parent.name == "logs" and p.parents[1].name == ".system_generated":
        return "agy"
    if "agent-transcripts" in p.parts:
        return "cursor"
    return "claude"

_CODEX_ID = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")

def session_id_of(path):
    """The session id shown everywhere (picker, header) and matched by --session."""
    p = Path(path)
    t = detect_agent_type(p)
    if t == "agy":
        return p.parents[2].name
    if t == "codex":
        m = _CODEX_ID.search(p.name)
        if m:
            return m.group(1)
    return p.stem

_AGY_WS = {"mtime": None, "map": {}}

def agy_workspaces():
    """conversationId -> workspace, from the AGY CLI prompt history (re-read when it changes)."""
    try:
        mt = AGY_HISTORY.stat().st_mtime
    except OSError:
        return _AGY_WS["map"]
    if mt != _AGY_WS["mtime"]:
        m = {}
        try:
            with open(AGY_HISTORY, encoding="utf-8", errors="replace") as fh:
                for l in fh:
                    if '"conversationId"' not in l:
                        continue
                    try:
                        d = json.loads(l)
                    except Exception:
                        continue
                    if d.get("conversationId") and d.get("workspace"):
                        m[d["conversationId"]] = d["workspace"]
        except OSError:
            pass
        _AGY_WS.update(mtime=mt, map=m)
    return _AGY_WS["map"]

def agy_session_cwd(path):
    """Workspace of an AGY conversation: prompt history first, else the first run_command Cwd."""
    cid = Path(path).parents[2].name
    ws = agy_workspaces().get(cid)
    if ws:
        return ws
    if path in _CWD_CACHE:
        return _CWD_CACHE[path]
    cwd = None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, l in enumerate(fh):
                if i > 200:
                    break
                m = re.search(r'"Cwd":"((?:[^"\\]|\\.)*)"', l)
                if m:
                    cwd = agy_arg(json.loads(f'"{m.group(1)}"'))
                    break
    except Exception:
        pass
    _CWD_CACHE[path] = cwd
    return cwd

def agy_arg(v):
    """AGY stores tool args as JSON-encoded strings ('"ls -la"'); decode them."""
    if isinstance(v, str) and len(v) >= 2 and v[0] in '"[{':
        try:
            return json.loads(v)
        except Exception:
            pass
    return v

def agy_prompt(text):
    """The typed prompt inside AGY's <USER_REQUEST> wrapper (or the text itself)."""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text or "", re.S)
    return m.group(1) if m else (text or "")

def codex_session_cwd(path):
    if path in _CWD_CACHE:
        return _CWD_CACHE[path]
    cwd = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 30: break
                if '"session_meta"' in line or '"turn_context"' in line:
                    d = json.loads(line)
                    cwd = d.get("payload", {}).get("cwd")
                    if cwd: break
    except Exception:
        pass
    _CWD_CACHE[path] = cwd
    return cwd

def cursor_slug(path):
    """Cursor's project folder name for a path: strip leading /, then / and . become -."""
    return str(Path(path).resolve()).lstrip("/").replace("/", "-").replace(".", "-")

def cursor_project_matches(pdir, target_cwd):
    """Match a ~/.cursor/projects/<slug> dir to cwd exactly. Decoding the slug is lossy
    (dots and slashes both become -), so encode cwd instead."""
    if not target_cwd:
        return False
    try:
        return Path(pdir).name == cursor_slug(target_cwd)
    except Exception:
        return False

NO_COLOR = not sys.stdout.isatty() or os.environ.get("NO_COLOR")

def c(code, s):
    return s if NO_COLOR else f"\033[{code}m{s}\033[0m"
BOLD, DIM, RED, GREEN, YELLOW, CYAN, MAGENTA = "1", "2", "31", "32", "33", "36", "35"

def fmt_tok(n):
    if n >= 1_000_000: return f"{n/1_000_000:.2f}M"
    if n >= 1000: return f"{n/1000:.1f}k"
    return str(n)

_TS_MIN = datetime.min.replace(tzinfo=timezone.utc)

def parse_ts(ts):
    """Parse ISO or Cursor 'Wednesday, Nov 18, 2026, 5:39 PM (UTC)' timestamps.
    Always timezone-aware, so mixed sources sort without TypeError; naive stamps are local time."""
    if not ts or not isinstance(ts, str):
        return None
    s = ts.strip()
    dt = None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        m = re.match(r"(.*?)\s*\(([^)]*)\)\s*$", s)
        base, zone = (m.group(1), m.group(2)) if m else (s, "")
        try:
            dt = datetime.strptime(base, "%A, %b %d, %Y, %I:%M %p")
        except Exception:
            return None
        if zone.upper() in ("UTC", "GMT", "Z"):
            dt = dt.replace(tzinfo=timezone.utc)
    if dt.tzinfo is None:
        try:
            dt = dt.astimezone()  # interpret as local time
        except Exception:
            dt = dt.replace(tzinfo=timezone.utc)
    return dt

def ts_sort_key(ts):
    return parse_ts(ts) or _TS_MIN

def hhmm(ts):
    dt = parse_ts(ts)
    return dt.astimezone().strftime("%H:%M:%S") if dt else "--:--:--"

def project_dir_for(cwd):
    return PROJECTS / re.sub(r"[/.]", "-", str(cwd))

_ENTRYPOINTS = {}


def is_headless(f):
    """True for sessions started by `claude -p` / the SDK (entrypoint "sdk-cli"), not typed in a terminal."""
    if f not in _ENTRYPOINTS:
        ep = None
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for i, l in enumerate(fh):
                    if i > 50 or ep:
                        break
                    if '"entrypoint"' in l:
                        try:
                            ep = json.loads(l).get("entrypoint")
                        except Exception:
                            pass
        except OSError:
            pass
        if ep is None:  # not written yet: decide later
            return False
        _ENTRYPOINTS[f] = ep.startswith("sdk")
    return _ENTRYPOINTS[f]


_GLOB_CACHE = {}
GLOB_TTL = 5.0  # seconds; the follow loop calls session_files every second


def _cached_glob(key, fn):
    """Directory scans of other agents' (often large) session trees, reused for a few seconds."""
    hit = _GLOB_CACHE.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < GLOB_TTL:
        return hit[1]
    files = fn()
    _GLOB_CACHE[key] = (now, files)
    return files


def session_files(all_projects, cwd, headless=False, agent="auto"):
    files = []
    if agent in ("auto", "claude") and PROJECTS.exists():
        dirs = [d for d in PROJECTS.iterdir() if d.is_dir()] if all_projects else [project_dir_for(cwd)]
        claude_f = [f for d in dirs if d.exists() for f in d.glob("*.jsonl")]
        files.extend(f for f in claude_f if headless or not is_headless(f))

    if agent in ("auto", "codex") and CODEX_SESSIONS.exists():
        codex_f = _cached_glob("codex", lambda: list(CODEX_SESSIONS.glob("*/*/*/rollout-*.jsonl")))
        files.extend(f for f in codex_f if all_projects or same_dir(codex_session_cwd(f), cwd))

    if agent in ("auto", "cursor") and CURSOR_PROJECTS.exists():
        def scan():
            return [(p, list(p.glob("agent-transcripts/*/*.jsonl")))
                    for p in CURSOR_PROJECTS.iterdir() if p.is_dir()]
        for pdir, fs in _cached_glob("cursor", scan):
            if all_projects or cursor_project_matches(pdir, cwd):
                files.extend(fs)

    if agent in ("auto", "agy"):
        agy_f = _cached_glob("agy", lambda: [f for b in AGY_BRAINS if b.exists() for f in b.glob(AGY_GLOB)])
        files.extend(f for f in agy_f if all_projects or same_dir(agy_session_cwd(f), cwd))

    return files


def mtime(f):
    """mtime, or 0 for a file that vanished since a (cached) directory scan."""
    try:
        return f.stat().st_mtime
    except OSError:
        return 0


def newest_session(all_projects, cwd, headless=False, agent="auto"):
    files = [f for f in session_files(all_projects, cwd, headless, agent=agent) if mtime(f)]
    return max(files, key=mtime) if files else None

def born(f):
    st = f.stat()
    return getattr(st, "st_birthtime", st.st_ctime)

def context_of(usage):
    return (usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0))

def short_input(name, inp):
    if name == "Bash": return inp.get("description") or inp.get("command", "")[:60]
    if name in ("Read", "Write", "Edit", "Delete"):
        return Path(inp.get("file_path") or inp.get("path") or "").name
    if name == "Agent": return inp.get("description", "")
    if name == "Skill": return inp.get("skill", "")
    if name in ("Grep", "Glob"): return inp.get("pattern") or inp.get("glob_pattern", "")
    return next((str(v)[:50] for v in inp.values() if isinstance(v, str)), "")


def estimate_tokens(content):
    """Rough token count from transcript content (chars/4). Cursor logs no usage."""
    if isinstance(content, str):
        return max(0, len(content) // 4)
    if not isinstance(content, list):
        return 0
    n = 0
    for b in content:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            n += len(b.get("text") or "") // 4
        elif t == "tool_use":
            n += 8 + len(b.get("name") or "") // 4
            n += len(json.dumps(b.get("input", {}), ensure_ascii=False)) // 4
        elif t == "tool_result":
            n += len(result_text(b.get("content"))) // 4
        else:
            n += len(json.dumps(b, ensure_ascii=False)) // 4
    return n


def result_text(content, cap=20_000):
    if isinstance(content, list):
        content = "\n".join(b.get("text", "") if b.get("type") == "text" else f"[{b.get('type')}]"
                            for b in content if isinstance(b, dict))
    text = str(content or "")
    return text if len(text) <= cap else text[:cap] + f"\n… (+{len(text) - cap} chars)"


def find_skill_md(name, cwd):
    base = name.split(":")[-1]
    roots = []
    if cwd:
        roots.extend([Path(cwd) / ".claude" / "skills", Path(cwd) / ".cursor" / "skills", Path(cwd) / ".gemini" / "skills"])
    roots += [
        Path.home() / ".agents" / "skills",
        Path.home() / ".claude" / "skills",
        Path.home() / ".cursor" / "skills",
        Path.home() / ".codex" / "skills",
        Path.home() / ".gemini" / "skills",
        Path.home() / ".gemini" / "antigravity-cli" / "builtin" / "skills"
    ]
    for r in roots:
        if (r / base / "SKILL.md").exists():
            return r / base / "SKILL.md"
        for sub in (r / base).glob("**/SKILL.md") if (r / base).is_dir() else []:
            return sub
    for plug in [Path.home() / ".claude" / "plugins", Path.home() / ".gemini" / "config" / "plugins"]:
        if plug.exists():
            hit = next(plug.glob(f"**/skills/{base}/SKILL.md"), None) or next(plug.glob(f"**/{base}/SKILL.md"), None)
            if hit: return hit
    return None


class Tail:
    """Reads only the new complete lines of a growing JSONL file."""
    def __init__(self, path):
        self.path, self.pos, self.buf = Path(path), 0, ""

    def read(self):
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(self.pos)
                data = f.read()
                self.pos = f.tell()
        except FileNotFoundError:
            return []
        self.buf += data
        *lines, self.buf = self.buf.split("\n")
        out = []
        for l in lines:
            try: out.append(json.loads(l))
            except Exception: pass
        return out


def msg_hash(msg):
    return hashlib.sha256(json.dumps(msg, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode()).hexdigest()


# Models with a 1M-token window (Claude API model reference, 2026-11). Everything else,
# e.g. Haiku 4.5, Sonnet 4.5, Opus 4.5 and older, has 200K unless run with the [1m] suffix.
ONE_M_MODELS = re.compile(r"claude-(fable|mythos)|claude-(opus|sonnet|haiku)-5|claude-opus-4-[678]|claude-sonnet-4-6")


def context_window(model, peak=0):
    """Context window for a model id; past-200K usage proves a 1M window whatever the id says."""
    if "[1m]" in (model or "").lower() or ONE_M_MODELS.search(model or "") or peak > 200_000:
        return 1_000_000
    return 200_000


def is_real_prompt(text):
    """A message typed by the user, not a tag-wrapped injection or a subagent hand-back."""
    return (bool(text) and not text.startswith("<")
            and not text.startswith("Another Claude session sent a message")
            and not text.startswith("# AGENTS.md instructions"))  # Codex injects these as user turns


def first_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return next((b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"), "")
    return ""


class Agent:
    def __init__(self, aid):
        self.id, self.desc, self.type, self.model = aid, "", "", ""
        self.finished, self.context, self.tools, self.last_tool = False, 0, 0, ""
        self.skills, self.start, self.end = [], "", ""
        self.tool_use_id = ""   # the parent's Agent tool_use id (from meta.json)
        self.brief = ""         # the prompt the parent wrote
        self.report = ""        # SubagentHandback message, else the latest text the agent wrote
        self.handed_back = False
        self.events = []        # (ts, kind, data) in arrival order, for the focus view
        self.tool_names = {}    # tool_use_id -> tool name


class Session:
    def __init__(self, path):
        self.path = Path(path)
        self.agent_type = detect_agent_type(self.path)
        self.id = session_id_of(self.path)
        self.tail = Tail(path)
        if self.agent_type == "cursor":
            self.sub_dir = self.path.parent / "subagents"
        elif self.agent_type == "agy":
            self.sub_dir = self.path.parents[1] / "subagents"
        else:
            self.sub_dir = self.path.parent / self.id / "subagents"
        self.agent_tails, self.agents = {}, {}
        self.context, self.peak, self.out_tokens, self.compactions = 0, 0, 0, 0
        self.turns, self.model = 0, ""
        self.skill_calls = []      # (time, who, skill, how)
        self.skills_available = 0
        self.skills_added = []     # names that appeared in a later skill listing
        self._known_skills = None
        self.skill_reads = {}      # skill name -> set of files read inside it
        self.feed = []             # (time, who, tool, detail)
        self.agent_calls = 0
        self.last_prompt = ""
        self.results = {}          # tool_use_id -> (time, text, is_error)
        self.ctx_hist = []         # (time, ctx, input, cache_read, cache_new, output, prompt, msg_id)
        self.compact_ts = []
        self.cwd = ""
        self.main_out = []         # (time, text) the main thread wrote: replies and tool inputs
        self.prompt_ts = []        # times of real user prompts
        self.handback = {}         # agent id -> time its report reached the main thread
        # exact API requests, as Claude Code records them (see request_context)
        self.blobs = {}            # message hash -> message
        self.shapes = {}           # shape hash -> {"system": [...], "tools": [...]}
        self.requests = []         # api-request entries, in order
        self.req_of_msg = {}       # assistant message id -> api-request id that produced it
        self._run = []             # transcript entries of the API message being assembled
        self.cursor_msgs = []      # Cursor: [{role, content}, ...] as logged (no system/tools)
        self.ctx_window = 0        # window size the transcript reports (Codex), else 0
        self._feed_seq = 0         # monotonic: feed tie-breaker and synthetic tool ids
        self._last_ts = ""         # Cursor: last timestamp seen (most entries carry none)
        self._codex_prompt = ""    # Codex: last counted prompt (it can be logged twice)
        self._agy_pending = []     # AGY: tool ids of the latest planner response awaiting results

    # ---- main transcript -------------------------------------------------
    def update(self):
        if self.agent_type == "codex":
            self.update_codex()
            return
        elif self.agent_type == "cursor":
            self.update_cursor()
            return
        elif self.agent_type == "agy":
            self.update_agy()
            return
        for e in self.tail.read():
            self._event(e, who="main")
        if self.sub_dir.exists():
            for f in self.sub_dir.glob("agent-*.jsonl"):
                aid = f.stem.replace("agent-", "")
                t = self.agent_tails.setdefault(aid, Tail(f))
                a = self.agents.setdefault(aid, Agent(aid))
                for e in t.read():
                    self._agent_event(a, e)
            for m in self.sub_dir.glob("agent-*.meta.json"):
                aid = m.name.replace("agent-", "").replace(".meta.json", "")
                a = self.agents.setdefault(aid, Agent(aid))
                try:
                    meta = json.loads(m.read_text())
                    a.desc = meta.get("description", a.desc)
                    a.type = meta.get("agentType", a.type)
                    a.model = meta.get("model", a.model)
                    a.tool_use_id = meta.get("toolUseId", a.tool_use_id)
                    a.finished = bool(meta.get("finished", False))
                except Exception:
                    pass


    # ---- Codex adapter ---------------------------------------------------
    def update_codex(self):
        for e in self.tail.read():
            self._event_codex(e, who="main")

    def _codex_user(self, ts, text):
        """Count a Codex prompt once: newer rollouts log it only as a response_item,
        older ones as both a response_item and an event_msg user_message."""
        text = (text or "").strip()
        if not is_real_prompt(text) or text == self._codex_prompt:
            return
        self._codex_prompt = text
        self.turns += 1
        self.prompt_ts.append(ts)
        self.last_prompt = text.replace("\n", " ")

    def _event_codex(self, e, who="main"):
        t = e.get("type")
        ts = e.get("timestamp", "")
        p = e.get("payload", {})
        if t == "session_meta":
            self.id = p.get("id", self.id)
            self.cwd = p.get("cwd", self.cwd)
        elif t == "turn_context":
            self.cwd = p.get("cwd", self.cwd)
            self.model = p.get("model", self.model)
        elif t == "event_msg":
            pt = p.get("type")
            if pt == "user_message":
                self._codex_user(ts, p.get("message", ""))
            elif pt == "token_count":
                info = p.get("info")
                if info:
                    # last_token_usage is this request (= current context); total_* is cumulative
                    last = info.get("last_token_usage") or {}
                    tot = info.get("total_token_usage") or {}
                    inp = last.get("input_tokens", 0)
                    cached = last.get("cached_input_tokens", 0)
                    out = last.get("output_tokens", 0)
                    self.context = inp
                    self.peak = max(self.peak, self.context)
                    self.out_tokens = tot.get("output_tokens", self.out_tokens + out)
                    win = info.get("model_context_window")
                    if win and win > 0:
                        self.ctx_window = win
                    self.ctx_hist.append((ts, self.context, inp - cached, cached, 0, out, self.last_prompt, None))
        elif t == "response_item":
            pt = p.get("type")
            if pt == "message" and p.get("role") == "user":
                for blk in p.get("content", []):
                    if isinstance(blk, dict) and blk.get("type") == "input_text":
                        self._codex_user(ts, blk.get("text", ""))
            elif pt in ("function_call", "custom_tool_call", "local_shell_call"):
                name = p.get("name") or ("shell" if pt == "local_shell_call" else "tool")
                raw = p.get("arguments", p.get("input", p.get("action", {})))
                args = raw
                if isinstance(raw, str):
                    try:
                        args = json.loads(raw)
                    except Exception:
                        args = {"input": raw}
                if not isinstance(args, dict):
                    args = {"input": args}
                tid = p.get("call_id") or p.get("id") or self._next_tid("codex")
                self._tool(ts, who, name, args, tid)
                self.main_out.append((ts, json.dumps(args, ensure_ascii=False)[:20000]))
            elif pt in ("function_call_output", "custom_tool_call_output"):
                out = p.get("output", "")
                if isinstance(out, list):
                    out = "\n".join(b.get("text", "") for b in out if isinstance(b, dict))
                self.results[p.get("call_id")] = (ts, result_text(out), False)

    def _next_tid(self, prefix):
        """Synthetic tool id for transcripts that log none; never reused (the feed itself is capped)."""
        self._feed_seq += 1
        return f"{prefix}_{self._feed_seq}"

    # ---- Cursor adapter --------------------------------------------------
    CURSOR_IDLE_DONE = 120  # s without writes or turn_ended before a subagent counts as done

    def update_cursor(self):
        for e in self.tail.read():
            self._event_cursor(e, who="main")
        if self.sub_dir.exists():
            for f in self.sub_dir.glob("*.jsonl"):
                aid = f.stem
                t = self.agent_tails.setdefault(aid, Tail(f))
                a = self.agents.setdefault(aid, Agent(aid))
                new = t.read()
                if new and a.finished and not a.end:
                    a.finished = False  # it was only idle (a long tool call), not done
                for e in new:
                    self._agent_event_cursor(a, e)
                # Cursor writes turn_ended when a subagent ends; older builds write nothing,
                # so fall back to a long idle period (and undo it above if writes resume).
                if not a.finished and time.time() - mtime(f) > self.CURSOR_IDLE_DONE:
                    a.finished = True

    def _cursor_ts(self, content, fallback_file):
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                match = re.search(r"<timestamp>(.*?)</timestamp>", blk.get("text", ""))
                if match:
                    self._last_ts = match.group(1)
                    return self._last_ts, True
        if self._last_ts:
            return self._last_ts, False
        return datetime.fromtimestamp(mtime(fallback_file) or time.time()).isoformat(), False

    @staticmethod
    def _cursor_content(e):
        content = e.get("message", {}).get("content", [])
        return [{"type": "text", "text": content}] if isinstance(content, str) else content

    def _event_cursor(self, e, who="main"):
        role = e.get("role")
        content = self._cursor_content(e)
        ts, _ = self._cursor_ts(content, self.path)

        # Cursor transcripts have no API usage; estimate from logged content.
        approx = estimate_tokens(content)
        self.context += approx
        self.peak = max(self.peak, self.context)
        if role in ("user", "assistant"):
            self.cursor_msgs.append({"role": role, "content": content})

        if role == "user":
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    text = blk.get("text", "")
                    # Cursor attaches skills inline (no Skill tool / skill_listing events).
                    if "<manually_attached_skills>" in text:
                        for name in re.findall(r"Skill Name:\s*([^\n<]+)", text):
                            name = name.strip()
                            if name and not any(sc[2] == name and sc[3] == "attached" for sc in self.skill_calls):
                                self.skill_calls.append((ts, who, name, "attached", None, ""))
                        for m in re.finditer(r"Path:\s*([^\n]+/skills/(?:[^/\s]+/)*?([^/\s]+)/(SKILL\.md))", text):
                            self.skill_reads.setdefault(m.group(2), set()).add(Path(m.group(3)).name)
                    q = re.search(r"<user_query>(.*?)</user_query>", text, re.S)
                    prompt_text = q.group(1).strip() if q else text.strip()
                    # /task-manager style slash skills (not filesystem paths like /Users/...)
                    for name in re.findall(r"(?m)^/([\w-]+)(?=\s|$)", prompt_text):
                        if name.lower() in ("clear", "compact", "help", "model", "cost", "users", "home", "tmp", "var", "etc"):
                            continue
                        if not any(sc[2] == name and sc[3] == "/command" for sc in self.skill_calls):
                            self.skill_calls.append((ts, who, name, "/command", None, ""))
                    if is_real_prompt(prompt_text):
                        self.turns += 1
                        self.prompt_ts.append(ts)
                        self.last_prompt = prompt_text.replace("\n", " ")
        elif role == "assistant":
            out_approx = 0
            for blk in content:
                if not isinstance(blk, dict): continue
                ctype = blk.get("type")
                if ctype == "tool_use":
                    name = blk.get("name", "tool")
                    inp = blk.get("input", {})
                    cid = blk.get("id") or self._next_tid("cur")
                    self._tool(ts, who, name, inp, cid)  # counts Agent/Task in agent_calls
                    self.main_out.append((ts, json.dumps(inp, ensure_ascii=False)[:20000]))
                    out_approx += estimate_tokens([blk])
                    if name in ("Task", "Agent", "subagent"):
                        if name == "subagent":
                            self.agent_calls += 1
                        aid = str(cid)
                        a = self.agents.setdefault(aid, Agent(aid))
                        a.desc = short_input(name, inp)
                        a.type = name
                        a.start = a.start or ts
                elif ctype == "text" and blk.get("text"):
                    txt = blk.get("text")
                    self.main_out.append((ts, txt[:20000]))
                    out_approx += len(txt) // 4
            self.out_tokens += out_approx
            # mid = how many transcript msgs were in context after this round-trip
            mid = f"cursor:{len(self.cursor_msgs)}"
            self.req_of_msg[mid] = mid
            self.requests.append({
                "id": mid, "timestamp": ts, "querySource": "cursor-approx",
                "_upto": len(self.cursor_msgs), "_ctx": self.context,
            })
            self.ctx_hist.append((ts, self.context, self.context, 0, 0, out_approx,
                                  self.last_prompt, mid))

    def _agent_event_cursor(self, a, e):
        # Cursor ends subagents with {type: turn_ended, status: ...} (no role)
        if e.get("type") == "turn_ended" or e.get("status") in ("aborted", "completed", "error"):
            a.finished = True
            a.end = a.end or self._last_ts or datetime.now().isoformat()
            if e.get("error") and not a.report:
                a.report = str(e.get("error"))
            return
        role = e.get("role")
        content = self._cursor_content(e)
        # Subagent transcripts rarely include timestamps; inherit the parent's or the file mtime.
        ts, _ = self._cursor_ts(content, self.agent_tails[a.id].path)
        a.start = a.start or ts
        if role == "user":
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    text = blk.get("text", "")
                    if not a.brief:
                        a.brief = text
                        a.events.append((ts, "brief", text))
                    else:
                        a.events.append((ts, "note", text))
                    # Attached skills inlined into the subagent brief (Cursor).
                    for sk in re.findall(r"Skill Name:\s*([^\n<]+)", text):
                        sk = sk.strip()
                        if sk and sk not in a.skills:
                            a.skills.append(sk)
                            self.skill_calls.append((ts, f"agent:{a.id}", sk, "attached", None, ""))
                    for m in re.finditer(r"/skills/(?:[^/\s]+/)*?([^/\s]+)/(SKILL\.md)", text):
                        if m.group(1) not in a.skills:
                            a.skills.append(m.group(1))
                        self.skill_reads.setdefault(m.group(1), set()).add("SKILL.md")
        elif role == "assistant":
            for blk in content:
                if not isinstance(blk, dict): continue
                ctype = blk.get("type")
                if ctype == "text" and blk.get("text"):
                    a.report = blk.get("text")
                    a.events.append((ts, "text", a.report))
                elif ctype == "tool_use":
                    name = blk.get("name", "tool")
                    inp = blk.get("input", {})
                    # Cursor subagent tool_use often has no id; namespace by agent or keys collide in the feed.
                    raw = blk.get("id") or self._next_tid("e")
                    tid = raw if raw.startswith(a.id) else f"{a.id}:{raw}"
                    a.tools += 1
                    a.tool_names[tid] = name
                    a.last_tool = f"{name} {short_input(name, inp)}".strip()
                    a.events.append((ts, "tool", (name, short_input(name, inp), inp, tid)))
                    self._tool(ts, f"agent:{a.id}", name, inp, tid)
                    if name == "Skill":
                        sk = inp.get("skill", "?")
                        if sk not in a.skills:
                            a.skills.append(sk)

    # ---- AGY / Gemini adapter --------------------------------------------
    AGY_RESULT_TYPES = ("RUN_COMMAND", "VIEW_FILE", "EDIT_FILE", "WRITE_FILE", "GENERIC")

    def update_agy(self):
        for e in self.tail.read():
            self._event_agy(e, who="main")

    def _event_agy(self, e, who="main"):
        t = e.get("type")
        ts = e.get("created_at", "")
        if t == "USER_INPUT":
            text = agy_prompt(e.get("content", "")).strip()
            if is_real_prompt(text):
                self.turns += 1
                self.prompt_ts.append(ts)
                self.last_prompt = text.replace("\n", " ")
        elif t == "PLANNER_RESPONSE":
            self.model = e.get("model", self.model)
            in_tok = e.get("input_tokens")
            out_tok = e.get("output_tokens")
            if out_tok is not None:
                self.out_tokens += out_tok
            if in_tok is not None:
                # input_tokens excludes the cached prefix; the context is both
                cached = e.get("cache_read_tokens", 0) or 0
                self.context = in_tok + cached
                self.peak = max(self.peak, self.context)
                self.ctx_hist.append((ts, self.context, in_tok, cached, 0, out_tok or 0, self.last_prompt, None))
            # results arrive afterwards, one step per call, in call order
            self._agy_pending = []
            for tc in e.get("tool_calls", []):
                name = tc.get("name", "tool")
                args = {k: agy_arg(v) for k, v in (tc.get("args") or {}).items()}
                tid = self._next_tid("agy")
                self._agy_pending.append(tid)
                self._tool(ts, who, name, args, tid)
                self.main_out.append((ts, json.dumps(args, ensure_ascii=False)[:20000]))
                if name in ("invoke_subagent", "swarm", "run_workflow"):
                    self.agent_calls += 1
                    aid = f"sub_{len(self.agents)+1}"
                    a = self.agents.setdefault(aid, Agent(aid))
                    a.desc = str(args.get("Role") or args.get("toolSummary") or name)
                    a.type = str(args.get("TypeName") or name)
                    a.start = a.start or ts
        elif t in self.AGY_RESULT_TYPES and self._agy_pending:
            tid = self._agy_pending.pop(0)
            self.results[tid] = (ts, result_text(str(e.get("content", ""))), e.get("status") == "ERROR")

    def _event(self, e, who):
        t = e.get("type")
        ts = e.get("timestamp", "")
        self.cwd = self.cwd or e.get("cwd", "")
        if t in ("user", "assistant") and not e.get("isSidechain"):
            self._remember(e)
        if t == "api-request-blob":
            self.blobs[e.get("hash")] = e.get("message")
        elif t == "api-request-shape":
            self.shapes[e.get("shapeHash")] = e.get("shape") or {}
        elif t == "api-request":
            self._flush_run()
            self.requests.append(e)
        if t == "assistant" and not e.get("isSidechain"):
            m = e.get("message", {})
            if m.get("id") and e.get("requestRef"):
                self.req_of_msg[m["id"]] = e["requestRef"]
            self.model = m.get("model", self.model)
            u = m.get("usage")
            if u:
                self.context = context_of(u)
                self.peak = max(self.peak, self.context)
                mid = m.get("id")
                rec = (ts, self.context, u.get("input_tokens", 0), u.get("cache_read_input_tokens", 0),
                       u.get("cache_creation_input_tokens", 0), u.get("output_tokens", 0), self.last_prompt, mid)
                if self.ctx_hist and mid and self.ctx_hist[-1][-1] == mid:
                    self.out_tokens += rec[5] - self.ctx_hist[-1][5]
                    self.ctx_hist[-1] = rec
                else:
                    self.out_tokens += rec[5]
                    self.ctx_hist.append(rec)
            for blk in m.get("content", []):
                if blk.get("type") == "tool_use":
                    self._tool(ts, who, blk["name"], blk.get("input", {}), blk.get("id"))
                    self.main_out.append((ts, json.dumps(blk.get("input", {}), ensure_ascii=False)[:20_000]))
                elif blk.get("type") == "text" and blk.get("text"):
                    self.main_out.append((ts, blk["text"][:20_000]))
        elif t == "user":
            content = e.get("message", {}).get("content")
            self._results(ts, content)
            text = first_text(content)
            for aid in re.findall(r'<agent-message from="(\w+)"|<task-id>(\w+)</task-id>', text):
                self.handback.setdefault(aid[0] or aid[1], ts)
            if isinstance(content, str):
                cmd = re.search(r"<command-name>/?([^<]+)</command-name>", content)
                if cmd:
                    args = re.search(r"<command-args>(.*?)</command-args>", content, re.S)
                    self.skill_calls.append((ts, who, cmd.group(1).strip(), "/command", None,
                                             args.group(1).strip() if args else ""))
                elif is_real_prompt(content):
                    self.turns += 1
                    self.prompt_ts.append(ts)
                    self.last_prompt = content.strip().replace("\n", " ")
            elif isinstance(content, list) and any(b.get("type") == "text" and is_real_prompt(b.get("text", ""))
                                                   for b in content if isinstance(b, dict)):
                self.turns += 1
                self.prompt_ts.append(ts)
        elif t == "attachment":
            a = e.get("attachment", {})
            if a.get("type") == "skill_listing":
                names = [n.rstrip(":") for n in re.findall(r"^- ([\w:.\-/]+)", a.get("content", ""), re.M)]
                if self._known_skills is not None:
                    for n in names:
                        if n not in self._known_skills:
                            self.skills_added.append((ts, n))
                self._known_skills = (self._known_skills or set()) | set(names)
                self.skills_available = len(self._known_skills)
        elif t == "system" and e.get("subtype") in ("compact_boundary", "compaction"):
            self.compactions += 1
            self.compact_ts.append(ts)

    # ---- request reconstruction -------------------------------------------
    # Claude Code logs each API request as: a shape (system prompt + tools, by hash), and
    # messages = previous request's first `keep` messages + the `tail` hashes. A message that
    # is already a transcript entry isn't stored again as a blob, so we hash transcript
    # messages too, the same way: sha256 of sorted compact JSON of {role, content}. One API
    # message can span several transcript entries (one per block), so runs are merged as well.
    def _remember(self, e):
        m = e.get("message", {})
        msg = {"role": m.get("role"), "content": m.get("content")}
        self.blobs.setdefault(msg_hash(msg), msg)
        if isinstance(msg["content"], str):  # sometimes sent as a single text block
            wrapped = {"role": msg["role"], "content": [{"type": "text", "text": msg["content"]}]}
            self.blobs.setdefault(msg_hash(wrapped), wrapped)
        last = self._run[-1] if self._run else None
        if last and (last[0] != msg["role"] or (msg["role"] == "assistant" and last[1] != m.get("id"))):
            self._flush_run()
        self._run.append((msg["role"], m.get("id"), msg["content"]))

    def _flush_run(self):
        if len(self._run) > 1:
            content = []
            for _, _, c in self._run:
                content += c if isinstance(c, list) else [{"type": "text", "text": c}]
            msg = {"role": self._run[0][0], "content": content}
            self.blobs.setdefault(msg_hash(msg), msg)
        self._run = []

    def request_context(self, req):
        """(shape, messages) exactly as sent with this api-request. Unresolved messages are None."""
        if req.get("querySource") == "cursor-approx":
            # Cursor only logs chat turns — no system prompt or tool definitions.
            upto = int(req.get("_upto") or len(self.cursor_msgs))
            return {}, self.cursor_msgs[:upto]
        msgs = []
        src = req.get("querySource")
        for r in self.requests:
            if r.get("querySource") != src:
                continue
            msgs = msgs[:int(r.get("keep") or 0)] + [self.blobs.get(h) for h in r.get("tail", [])]
            if r is req:
                break
        return self.shapes.get(req.get("shapeHash"), {}), msgs

    def request_for(self, msg_id=None):
        """The request behind an assistant message, or the latest main-thread request."""
        if self.agent_type == "cursor":
            if msg_id:
                return next((r for r in self.requests if r.get("id") == msg_id), None)
            if self.cursor_msgs:
                return self.requests[-1] if self.requests else {
                    "id": "cursor:latest", "timestamp": "", "querySource": "cursor-approx",
                    "_upto": len(self.cursor_msgs), "_ctx": self.context,
                }
            return None
        if msg_id:
            rid = self.req_of_msg.get(msg_id)
            return next((r for r in self.requests if r.get("id") == rid), None)
        return self.requests[-1] if self.requests else None

    def real_context(self, req):
        """The context size the API reported for the response to this request, if known."""
        if req.get("querySource") == "cursor-approx":
            return int(req.get("_ctx") or self.context or 0)
        rid = req.get("id")
        for rec in reversed(self.ctx_hist):
            if self.req_of_msg.get(rec[-1]) == rid:
                return rec[1]
        return 0

    def _results(self, ts, content):
        if not isinstance(content, list):
            return
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                self.results[b.get("tool_use_id")] = (ts, result_text(b.get("content")), bool(b.get("is_error")))

    def _agent_for_who(self, who):
        """Resolve 'agent:<id-prefix>' from the activity feed back to an Agent."""
        if not who or not str(who).startswith("agent:"):
            return None
        key = str(who)[6:]
        if not key:
            return None
        if key in self.agents:
            return self.agents[key]
        return next((a for aid, a in self.agents.items() if aid.startswith(key)), None)

    def _note_agent_skill(self, who, skill):
        a = self._agent_for_who(who)
        if a is not None and skill and skill not in a.skills:
            a.skills.append(skill)

    def _tool(self, ts, who, name, inp, tid=None):
        self._feed_seq += 1
        # (ts, who, tool, detail, tid, input, seq) — seq breaks ties when Cursor stamps share a minute
        self.feed.append((ts, who, name, short_input(name, inp), tid, inp, self._feed_seq))
        self.feed = sorted(self.feed, key=lambda x: (ts_sort_key(x[0]), x[6]))[-300:]
        if name in ("Agent", "Task"):
            self.agent_calls += 1
        if name == "Skill":
            skill = inp.get("skill", "?")
            self.skill_calls.append((ts, who, skill, "auto/Skill", tid, inp.get("args", "")))
            self._note_agent_skill(who, skill)
        # Claude uses file_path; Cursor Read uses path; Shell/Bash may mention skill paths in the command.
        if name == "Read":
            text = inp.get("file_path") or inp.get("path") or ""
        elif name in ("Bash", "Shell"):
            text = inp.get("command", "")
        else:
            text = ""
        for m in re.finditer(r"/skills/(?:[^/\s]+/)*?([^/\s]+)/(SKILL\.md|(?:references|scripts|assets)/[^\s'\"|;&]+)", text):
            skill, fname = m.group(1), m.group(2)
            self.skill_reads.setdefault(skill, set()).add(Path(fname).name)
            self._note_agent_skill(who, skill)
            # Cursor has no Skill tool — a Read of SKILL.md counts as an invocation.
            if self.agent_type == "cursor" and fname == "SKILL.md":
                if not any(c[2] == skill and c[3] == "read/SKILL.md" for c in self.skill_calls):
                    self.skill_calls.append((ts, who, skill, "read/SKILL.md", tid, ""))

    # ---- subagent transcripts -------------------------------------------
    def _agent_event(self, a, e):
        t, ts = e.get("type"), e.get("timestamp", "")
        if t not in ("user", "assistant"):
            return
        a.start = a.start or ts
        a.end = ts or a.end
        content = e.get("message", {}).get("content")
        if t == "user":
            self._results(ts, content)
            if isinstance(content, str):
                if not a.brief and not a.events:
                    a.brief = content
                    a.events.append((ts, "brief", content))
                else:
                    a.events.append((ts, "note", content))
                return
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_result":
                    tid = b.get("tool_use_id")
                    if a.tool_names.get(tid) == "SubagentHandback":
                        continue
                    a.events.append((ts, "result", (tid, a.tool_names.get(tid, "?"),
                                                    result_text(b.get("content")), bool(b.get("is_error")))))
                elif b.get("type") == "text" and b.get("text"):
                    a.events.append((ts, "note", b["text"]))
            return
        m = e.get("message", {})
        u = m.get("usage")
        if u:
            a.context = context_of(u)
        for blk in m.get("content", []):
            kind = blk.get("type")
            if kind == "text" and blk.get("text", "").strip():
                if not a.handed_back:
                    a.report = blk["text"]
                a.events.append((ts, "text", blk["text"]))
            elif kind == "thinking" and blk.get("thinking", "").strip():
                a.events.append((ts, "thinking", blk["thinking"]))
            elif kind == "tool_use" and blk["name"] == "SubagentHandback":
                a.handed_back = True
                a.tool_names[blk.get("id")] = "SubagentHandback"
                a.report = str(blk.get("input", {}).get("message", ""))
                a.events.append((ts, "report", a.report))
            elif kind == "tool_use":
                name, inp, tid = blk["name"], blk.get("input", {}), blk.get("id")
                a.tools += 1
                a.tool_names[tid] = name
                a.last_tool = f'{name} {short_input(name, inp)}'.strip()
                a.events.append((ts, "tool", (name, short_input(name, inp), inp, tid)))
                if name == "Skill":
                    a.skills.append(inp.get("skill", "?"))
                self._tool(ts, f"agent:{a.id[:6]}", name, inp, tid)

    # ---- brief vs result ----------------------------------------------------
    def report_of(self, a):
        if a.report.strip():
            return a.report
        res = self.results.get(a.tool_use_id)  # a foreground agent's report is the Agent call's result
        if res and not res[1].startswith("Async agent launched"):
            return res[1]
        return ""

    def usage(self, a):
        """Heuristic: how much of what the agent found shows up in what the main thread wrote next.

        Terms that were already in the brief don't count: the parent knew them before.
        The window runs from the hand-back (or the agent's last event) to the next user prompt.
        """
        report = self.report_of(a)
        key = (a.id, a.finished, len(report), len(self.main_out), len(self.prompt_ts))
        cached = getattr(a, "_usage", None)
        if cached and cached[0] == key:
            return cached[1]
        res = {"verdict": "running", "score": None, "used": [], "unused": [], "window": 0}
        if a.finished:
            start = self.handback.get(a.id) or a.end
            stop = next((p for p in self.prompt_ts if p > start), None)
            later = [txt for ts, txt in self.main_out if ts >= start and (stop is None or ts < stop)]
            res["window"] = len(later)
            hay = "\n".join(later).lower()
            terms = report_terms(report, a.brief)
            for term, weight in terms:
                (res["used"] if term.lower() in hay else res["unused"]).append((term, weight))
            total = sum(w for _, w in terms)
            if not report.strip():
                res["verdict"] = "no report"
            elif not later:
                res["verdict"] = "not read yet"
            elif not total:
                res["verdict"] = "nothing new"
            else:
                res["score"] = sum(w for _, w in res["used"]) / total
                res["verdict"] = "used" if res["score"] >= 0.3 else "partly" if res["score"] >= 0.1 else "ignored?"
        a._usage = (key, res)
        return res


STOPWORDS = set("""
about above according actually additional already although another anything because before being below
between change changes changed check checked could currently different directly during either everything
example exactly existing following function functions however instead itself likely might nothing number
others otherwise output possible probably question really result results returns second should similar
something specific still summary through together though under until using whether which within without
would yourself recommend recommendation important including""".split())


def report_terms(report, brief, cap=60):
    """Distinctive terms of a report that were not in the brief, as (term, weight).

    Weight 2: paths, file names, `code spans`, identifiers. Weight 1: long plain words.
    """
    known = brief.lower()
    seen, out = set(), []

    def add(term, w):
        k = term.lower().strip(".,:;()[]'\"")
        if len(k) < 4 or k in seen or k in known:
            return
        seen.add(k)
        out.append((k, w))

    for m in re.findall(r"`([^`\n]{3,60})`", report):
        add(m, 2)
    for m in re.findall(r"[\w.~-]+/[\w./-]*\w|\b[\w-]+\.(?:py|js|ts|tsx|jsx|md|json|jsonl|ya?ml|toml|go|rs|sh|sql|css|html)\b", report):
        add(m, 2)
    for m in re.findall(r"\b[a-z]+_[a-z0-9_]+\b|\b[a-z]+[A-Z][A-Za-z0-9]+\b|\b[A-Z][a-z]+[A-Z][A-Za-z0-9]+\b", report):
        add(m, 2)
    for m in re.findall(r"\b[A-Za-z]{8,}\b", report):
        if m.lower() not in STOPWORDS:
            add(m, 1)
    out.sort(key=lambda x: -x[1])
    return out[:cap]


def brief_hints(brief):
    """A few cheap, honest signals about a brief."""
    words = len(brief.split())
    files = len(set(re.findall(r"[\w.~-]*/[\w./-]+\.\w+|\b[\w-]+\.(?:py|js|ts|tsx|md|json|ya?ml|toml|go|rs|sh)\b", brief)))
    asks = bool(re.search(r"\b(return|report|respond|reply|give me|list|summar|output|format|deliver)", brief, re.I))
    return words, files, asks


CHARS_PER_TOKEN = 3.7      # rough average for English, code and JSON
IMAGE_TOKENS = 1600        # a typical screenshot; base64 size says nothing useful

CATEGORIES = ["system prompt", "tool definitions", "deferred tools", "reminders & attachments", "user prompts",
              "assistant replies", "thinking", "tool calls", "tool results", "images", "not recorded"]


def block_text(b):
    """The part of a content block that takes up context, as text."""
    t = b.get("type")
    if t == "text":
        return b.get("text", "")
    if t == "thinking":
        return b.get("thinking", "")
    if t == "tool_use":
        return json.dumps(b.get("input", {}), ensure_ascii=False)
    if t == "tool_result":
        c = b.get("content")
        if isinstance(c, list):
            return "\n".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
        return str(c or "")
    return json.dumps(b, ensure_ascii=False)


def context_items(shape, msgs):
    """Everything in one API request as dicts: cat, label, tokens (estimated), text, where."""
    items = []

    def add(cat, label, text, where, tokens=None):
        items.append({"cat": cat, "label": label, "text": text, "where": where,
                      "tokens": tokens if tokens is not None else len(text) / CHARS_PER_TOKEN})

    for i, b in enumerate(shape.get("system") or []):
        text = b.get("text", "") if isinstance(b, dict) else str(b)
        add("system prompt", f"system block {i + 1} · " + text.strip().split("\n")[0][:60], text, "system")
    for tdef in shape.get("tools") or []:
        add("tool definitions", tdef.get("name", "?"), json.dumps(tdef, indent=1, ensure_ascii=False), "tools")

    names = {}  # tool_use id -> (name, short)
    for mi, m in enumerate(msgs):
        where = f"msg {mi + 1}"
        if m is None:
            add("not recorded", "message not found in the transcript", "", where, 0)
            continue
        role, content = m.get("role"), m.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
        for b in blocks:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "tool_addition":
                d = b.get("tool", {})
                d = d.get("definition", d) if isinstance(d, dict) else {}
                add("deferred tools", d.get("name", "?"), json.dumps(d, indent=1, ensure_ascii=False), where)
            elif t in ("image", "document"):
                add("images", t, f"[{t}]", where, IMAGE_TOKENS)
            elif t == "tool_use":
                name, inp = b.get("name", "?"), b.get("input", {})
                names[b.get("id")] = (name, short_input(name, inp))
                add("tool calls", f"{name} · {short_input(name, inp)}", json.dumps(inp, indent=1, ensure_ascii=False), where)
            elif t == "tool_result":
                name, short = names.get(b.get("tool_use_id"), ("?", ""))
                add("tool results", f"{name} · {short}" + (" · ERROR" if b.get("is_error") else ""), block_text(b), where)
                for x in b.get("content") if isinstance(b.get("content"), list) else []:
                    if isinstance(x, dict) and x.get("type") in ("image", "document"):
                        add("images", f"{x['type']} in {name} result", f"[{x['type']}]", where, IMAGE_TOKENS)
            elif t == "thinking" or t == "redacted_thinking":
                text = block_text(b)
                add("thinking", text.strip().split("\n")[0][:70] or "(hidden: only the signature is stored)", text, where)
            elif t == "text":
                text = b.get("text", "")
                # Cursor wraps the real prompt in <user_query>; treat that as a user prompt.
                uq = re.search(r"<user_query>(.*?)</user_query>", text, re.S)
                prompt_text = uq.group(1).strip() if uq else text
                first = prompt_text.strip().split("\n")[0][:70] if uq else text.strip().split("\n")[0][:70]
                if role == "assistant":
                    add("assistant replies", first, text, where)
                elif uq and is_real_prompt(prompt_text):
                    add("user prompts", first, prompt_text, where)
                elif role == "system" or text.lstrip().startswith("<") or not is_real_prompt(text):
                    tag = re.match(r"\s*<([\w-]+)", text)
                    add("reminders & attachments", (f"<{tag.group(1)}> " if tag else "") + first[:60], text, where)
                else:
                    add("user prompts", first, text, where)
            else:
                add("reminders & attachments", t or "?", block_text(b), where)
    return items


def elapsed(start, end):
    try:
        a = datetime.fromisoformat(start.replace("Z", "+00:00"))
        b = datetime.fromisoformat(end.replace("Z", "+00:00"))
        sec = int((b - a).total_seconds())
        return f"{sec // 60}m{sec % 60:02d}s" if sec >= 60 else f"{sec}s"
    except Exception:
        return "—"


def bar(frac, width):
    frac = max(0.0, min(1.0, frac))
    n = int(round(frac * width))
    color = GREEN if frac < 0.5 else YELLOW if frac < 0.8 else RED
    return c(color, "█" * n) + c(DIM, "░" * (width - n))


def render(s, limit):
    if not limit:  # auto: the window the transcript reports, else infer it from the model
        limit = s.ctx_window or context_window(s.model, s.peak)
    cols = shutil.get_terminal_size((100, 40)).columns
    w = max(60, min(cols, 120))
    L = []
    hr = c(DIM, "─" * w)
    L.append(c(BOLD, f"AGENT X-RAY [{s.agent_type.upper()}]") + c(DIM, f"  session {s.id[:8]}  ·  {project_name_of(s.path)[:50]}  ·  {datetime.now():%H:%M:%S}"))
    if s.last_prompt:
        L.append(c(DIM, "last prompt: ") + s.last_prompt[: w - 16])
    L.append(hr)

    # context
    frac = s.context / limit if limit else 0
    L.append(c(BOLD, "CONTEXT ") + f"{fmt_tok(s.context)} / {fmt_tok(limit)}  ({frac:.0%})  "
             + c(DIM, f"peak {fmt_tok(s.peak)} · total output {fmt_tok(s.out_tokens)} · compactions {s.compactions} · model {s.model or '?'}"))
    L.append("  " + bar(frac, w - 4))
    L.append(hr)

    # agents
    running = [a for a in s.agents.values() if not a.finished]
    done = [a for a in s.agents.values() if a.finished]
    L.append(c(BOLD, "AGENTS ") + f"launched {s.agent_calls}  ·  "
             + c(YELLOW, f"running {len(running)}") + "  ·  " + c(GREEN, f"finished {len(done)}"))
    show = sorted(running, key=lambda a: a.start, reverse=True) + sorted(done, key=lambda a: a.start, reverse=True)
    for a in show[:8]:
        st = c(YELLOW, "● running ") if not a.finished else c(GREEN, "✓ done     ")
        sk = c(MAGENTA, " skills:" + ",".join(dict.fromkeys(a.skills))) if a.skills else ""
        u = s.usage(a)
        used = f"  {u['verdict']}" + (f" {u['score']:.0%}" if u["score"] is not None else "") if a.finished else ""
        line = f"  {st} {a.desc[:34]:34} {c(DIM, (a.type or '')[:16]):16} ctx {fmt_tok(a.context):>6}  tools {a.tools:>3}{used}  {c(DIM, a.last_tool[:30])}{sk}"
        L.append(line)
    if len(show) > 8:
        L.append(c(DIM, f"  … and {len(show) - 8} more"))
    L.append(hr)

    # skills
    L.append(c(BOLD, "SKILLS ") + f"available {s.skills_available}  ·  invoked {len(s.skill_calls)}"
             + (f"  ·  new this session {len(s.skills_added)}" if s.skills_added else ""))
    for ts, who, name, how, *_ in s.skill_calls[-6:]:
        L.append(f"  {c(DIM, hhmm(ts))}  {c(MAGENTA, name):40} {c(DIM, how)}  {c(DIM, who)}")
    for ts, name in s.skills_added[-3:]:
        L.append(f"  {c(DIM, hhmm(ts))}  {c(CYAN, '+ ' + name)}  {c(DIM, 'added to listing')}")
    if s.skill_reads:
        reads = "  ·  ".join(f"{k}: {', '.join(sorted(v))}" for k, v in list(s.skill_reads.items())[-3:])
        L.append(c(DIM, "  skill files read → ") + reads[: w - 28])
    L.append(hr)

    # feed
    L.append(c(BOLD, "RECENT ACTIVITY"))
    for ts, who, name, detail, *_ in s.feed[-10:][::-1]:  # feed is kept sorted oldest → newest
        whoc = c(CYAN, f"{who:12}") if who != "main" else c(DIM, f"{who:12}")
        L.append(f"  {c(DIM, hhmm(ts))}  {whoc} {c(BOLD, f'{name[:10]:10}')} {detail[: w - 38]}")
    return "\n".join(L)


def _json_lines(lines, needle):
    """Parsed JSON of the lines containing needle, newest first."""
    for l in reversed(lines):
        if needle in l:
            try:
                yield json.loads(l)
            except Exception:
                pass


def _clean(text):
    return text.strip().replace("\n", " ")


def last_prompt_of(path, tail_bytes=400_000):
    """The latest user prompt in the file, read cheaply from the end across agents.
    Falls back to the start of the file: big tool outputs can push the prompt out of the tail."""
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(max(0, size - tail_bytes))
            tail = fh.read().decode("utf-8", "replace").split("\n")
            head = []
            if size > tail_bytes:
                fh.seek(0)
                head = fh.read(min(tail_bytes, size - tail_bytes)).decode("utf-8", "replace").split("\n")
    except OSError:
        return ""
    return _last_prompt_in(path, tail) or (_last_prompt_in(path, head) if head else "")


def _last_prompt_in(path, lines):
    agent = detect_agent_type(path)
    if agent == "codex":
        for d in _json_lines(lines, '"user"'):
            pl = d.get("payload", {})
            if pl.get("type") == "user_message" and is_real_prompt(pl.get("message", "").strip()):
                return _clean(pl["message"])
            if pl.get("type") == "message" and pl.get("role") == "user":
                for blk in pl.get("content", []):
                    text = blk.get("text", "").strip() if isinstance(blk, dict) else ""
                    if blk.get("type") == "input_text" and is_real_prompt(text):
                        return _clean(text)
    elif agent == "cursor":
        for d in _json_lines(lines, '"user"'):
            if d.get("role") != "user":
                continue
            content = d.get("message", {}).get("content", [])
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    text = blk.get("text", "")
                    q = re.search(r"<user_query>(.*?)</user_query>", text, re.S)
                    if q:
                        return _clean(q.group(1))
                    if is_real_prompt(text.strip()):
                        return _clean(text)
    elif agent == "agy":
        for d in _json_lines(lines, '"USER_INPUT"'):
            text = agy_prompt(str(d.get("content", ""))).strip()
            if d.get("type") == "USER_INPUT" and is_real_prompt(text):
                return _clean(text)
    else:
        for e in _json_lines(lines, '"type":"user"'):
            content = first_text(e.get("message", {}).get("content"))
            if content.strip() and is_real_prompt(content):
                return _clean(content)
    return ""


def project_name_of(f):
    """Short project label for the picker's --all view."""
    t = detect_agent_type(f)
    cwd = codex_session_cwd(f) if t == "codex" else agy_session_cwd(f) if t == "agy" else None
    if cwd:
        return Path(cwd).name
    if t == "cursor":
        return f.parents[2].name  # the slug: lossy to decode, shown as is
    if t in ("codex", "agy"):
        return f"({t}: unknown)"
    return f.parent.name


def list_sessions(all_projects, cwd, n, headless=False, agent="auto"):
    files = [f for f in session_files(all_projects, cwd, headless, agent=agent) if mtime(f)]
    return sorted(files, key=mtime, reverse=True)[:n]


def resolve_session(arg, agent="auto"):
    """A path, or a session id / id prefix of the chosen agent(s); newest match wins."""
    p = Path(arg).expanduser()
    if p.exists():
        return p
    if not re.fullmatch(r"[\w-]+", arg):
        return None
    globs = {
        "claude": [(PROJECTS, f"*/{arg}*.jsonl")],
        # rollout-<timestamp>-<uuid>.jsonl: match the uuid, not the timestamp
        "codex": [(CODEX_SESSIONS, f"*/*/*/rollout-*-{arg}*.jsonl")],
        "cursor": [(CURSOR_PROJECTS, f"*/agent-transcripts/*/{arg}*.jsonl")],
        "agy": [(b, f"{arg}*/.system_generated/logs/transcript.jsonl") for b in AGY_BRAINS],
    }
    hits = []
    for name, pats in globs.items():
        if agent in ("auto", name):
            for root, pat in pats:
                if root.exists():
                    hits += [h for h in root.glob(pat)
                             if name != "codex" or session_id_of(h).startswith(arg)]
    return max(hits, key=mtime) if hits else None


# ---------------------------------------------------------------- Textual UI
from rich.console import Group
from rich.markdown import Markdown
from rich.rule import Rule
from rich.syntax import Syntax
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Header, Label, RichLog, Sparkline, Static

AUTO = "__auto__"


def kv(*pairs):
    """Aligned 'label  value' lines."""
    t = Text()
    for k, v in pairs:
        t.append(f"{k:>14}  ", style="dim")
        t.append(v if isinstance(v, Text) else Text(str(v)))
        t.append("\n")
    return t


def code(text, lexer):
    return Syntax(text, lexer, theme="monokai", word_wrap=True, background_color="default")


def result_block(s, tid):
    if not tid or tid not in s.results:
        return Text("(no result yet)", style="dim italic")
    ts, text, err = s.results[tid]
    head = Text(f"{hhmm(ts)}  ", style="dim") + (Text("ERROR", style="bold red") if err else Text("ok", style="green"))
    return Group(head, Text(text or "(empty)", style="red" if err else ""))


class Detail(ModalScreen):
    """Scrollable read-only dialog."""
    BINDINGS = [("escape", "close", "close"), ("q", "close", "close")]

    def __init__(self, title, body):
        super().__init__()
        self.box_title, self.body = title, body

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="detail", classes="dialog") as v:
            v.border_title = self.box_title
            v.border_subtitle = "Esc closes · ↑↓ PgUp PgDn scroll"
            yield Static(self.body)

    def on_mount(self):
        self.query_one("#detail").focus()

    def action_close(self):
        self.dismiss()


class ContextDetail(ModalScreen):
    BINDINGS = [("escape", "close", "close"), ("q", "close", "close"), ("d", "inside", "what's in context")]

    def __init__(self, s, limit):
        super().__init__()
        self.s, self.limit = s, limit

    def compose(self) -> ComposeResult:
        s, h = self.s, self.s.ctx_hist
        with Vertical(id="ctxdialog", classes="dialog") as v:
            v.border_title = f"Context · session {s.id[:8]}"
            v.border_subtitle = "d what's in the context now · Enter what was in it for that response · Esc closes"
            last = h[-1] if h else None
            frac = s.context / self.limit if self.limit else 0
            yield Static(kv(
                ("current", Text(f"{s.context:,} tokens  ({frac:.1%} of {fmt_tok(self.limit)})", style="bold")),
                ("remaining", f"{max(0, self.limit - s.context):,} tokens"),
                ("peak", f"{s.peak:,}"),
                ("last call", f"input {last[2]:,} · cache read {last[3]:,} · cache created {last[4]:,} · output {last[5]:,}"
                 if last else "—"),
                ("total output", f"{s.out_tokens:,} tokens in {len(h)} responses"),
                ("compactions", ", ".join(hhmm(t) for t in s.compact_ts) or "none"),
                ("model", s.model or "?"),
            ))
            yield Label(Text("context over time (one bar per model response)", style="dim"))
            yield Sparkline([r[1] for r in h] or [0], id="spark")
            yield DataTable(id="ctxtable", cursor_type="row", zebra_stripes=True)

    def on_mount(self):
        t = self.query_one("#ctxtable", DataTable)
        t.add_columns("time", "context", "Δ", "input", "cache read", "cache created", "output", "turn prompt")
        prev = 0
        rows = []
        for i, (ts, ctx, inp, cr, cn, out, prompt, mid) in enumerate(self.s.ctx_hist):
            d = ctx - prev
            prev = ctx
            dt = Text(f"{'+' if d >= 0 else ''}{fmt_tok(abs(d)) if d >= 0 else '-' + fmt_tok(-d)}",
                      style="red" if d > 20_000 else "yellow" if d > 5_000 else "green" if d < 0 else "dim")
            rows.append((str(i), (hhmm(ts), fmt_tok(ctx), dt, fmt_tok(inp), fmt_tok(cr), fmt_tok(cn), fmt_tok(out),
                                  Text(prompt[:70], style="dim"))))
        for key, r in reversed(rows):
            t.add_row(*r, key=key)
        t.focus()

    def open_inside(self, req, label):
        if req is None:
            if self.s.agent_type != "claude":
                self.app.notify("What's-in-context needs Claude Code's request log; "
                                f"{self.s.agent_type} transcripts don't include it.",
                                severity="warning", timeout=6)
            else:
                self.app.notify("No request log for this session: it was recorded by an older Claude Code "
                                "version, or this response has no logged request.", severity="warning", timeout=6)
            return
        self.app.push_screen(ContextContents(self.s, req, label))

    def action_inside(self):
        self.open_inside(self.s.request_for(), "now (latest request)")

    def on_data_table_row_selected(self, ev: DataTable.RowSelected):
        ev.stop()
        ts, ctx, *_, mid = self.s.ctx_hist[int(ev.row_key.value)]
        self.open_inside(self.s.request_for(mid), f"response at {hhmm(ts)} · {fmt_tok(ctx)}")

    def action_close(self):
        self.dismiss()


CAT_STYLE = {"system prompt": "blue", "tool definitions": "magenta", "deferred tools": "medium_purple",
             "reminders & attachments": "cyan", "user prompts": "bold white", "assistant replies": "green",
             "thinking": "grey62", "tool calls": "yellow", "tool results": "dark_orange", "images": "pink1",
             "not recorded": "red"}


class ContextContents(ModalScreen):
    """What one API request carried: system prompt, tools, every message block, with sizes."""
    BINDINGS = [("escape", "close", "close"), ("q", "close", "close"), ("o", "sort", "order/size"),
                ("g", "group", "group by category")]

    def __init__(self, s, req, label):
        super().__init__()
        self.s, self.req, self.label = s, req, label
        self.by_size, self.grouped = True, False
        shape, msgs = s.request_context(req)
        self.items = context_items(shape, msgs)
        self.n_msgs = len(msgs)
        est = sum(i["tokens"] for i in self.items)
        self.real = s.real_context(req)
        # scale so the parts add up to what the API reported; the split stays an estimate
        self.scale = self.real / est if self.real and est else 1.0
        for i in self.items:
            i["tokens"] *= self.scale

    def compose(self) -> ComposeResult:
        with Vertical(id="ccdialog", classes="dialog"):
            yield Static(id="ccsum")
            yield DataTable(id="cctable", cursor_type="row", zebra_stripes=True)

    def on_mount(self):
        box = self.query_one("#ccdialog")
        box.border_title = f"Inside the context · {self.label}"
        box.border_subtitle = "Enter opens an item · o order/size · g group by category · Esc closes"
        self.query_one("#ccsum", Static).update(self.summary())
        t = self.query_one("#cctable", DataTable)
        t.add_columns("≈ tokens", "%", "category", "item", "where")
        self.fill()
        t.focus()

    def summary(self):
        total = sum(i["tokens"] for i in self.items) or 1
        cats = {}
        for i in self.items:
            c = cats.setdefault(i["cat"], [0, 0])
            c[0] += i["tokens"]
            c[1] += 1
        p = self.req.get("params") or {}
        out = Text()
        out.append(f"{fmt_tok(int(total))} tokens", style="bold")
        out.append("  as reported by the API" if self.real else "  estimated from characters (no response yet)", style="dim")
        out.append(f" · {len(self.items)} items in {self.n_msgs} messages · request {hhmm(self.req.get('timestamp', ''))}"
                   f" · {self.req.get('querySource', '?')} · {p.get('model', '?')}\n", style="dim")
        width = 46
        for name in CATEGORIES:
            if name not in cats:
                continue
            tok, n = cats[name]
            frac = tok / total
            out.append(f"{name:>24} ", style=CAT_STYLE[name])
            out.append("█" * max(1, int(round(frac * width))) if tok else "", style=CAT_STYLE[name])
            out.append(f" {fmt_tok(int(tok))} · {frac:.0%} · {n} item{'s' * (n != 1)}", style="dim")
            if name == "tool results":
                per = {}
                for i in self.items:
                    if i["cat"] == name:
                        per[i["label"].split(" · ")[0]] = per.get(i["label"].split(" · ")[0], 0) + i["tokens"]
                top = sorted(per.items(), key=lambda kv: -kv[1])[:4]
                out.append("  (" + ", ".join(f"{k} {fmt_tok(int(v))}" for k, v in top) + ")", style="dim")
            out.append("\n")
        cm = (p.get("context_management") or {}).get("edits")
        if cm:
            out.append("context editing: " + ", ".join(e.get("type", "?") for e in cm) + "\n", style="dim")
        if self.req.get("querySource") == "cursor-approx":
            out.append("Estimated from the Cursor transcript (chat turns only). "
                       "System prompt, tool definitions, and tool results are not logged.", style="dim italic")
        else:
            out.append("The split between items is estimated from character counts"
                       + (", scaled to the real total." if self.real else ".") +
                       " The content is exactly what Claude Code sent.", style="dim italic")
        return out

    def fill(self):
        t = self.query_one("#cctable", DataTable)
        t.clear()
        total = sum(i["tokens"] for i in self.items) or 1
        rows = list(enumerate(self.items))
        if self.grouped:
            rows.sort(key=lambda r: (CATEGORIES.index(r[1]["cat"]), -r[1]["tokens"]))
        elif self.by_size:
            rows.sort(key=lambda r: -r[1]["tokens"])
        for idx, i in rows:
            tok = i["tokens"]
            style = "bold red" if tok > 10_000 else "yellow" if tok > 2_000 else ""
            t.add_row(Text(fmt_tok(int(tok)), style=style), Text(f"{tok / total:.1%}", style="dim"),
                      Text(i["cat"], style=CAT_STYLE[i["cat"]]), Text(i["label"][:70]),
                      Text(i["where"], style="dim"), key=str(idx))

    def on_data_table_row_selected(self, ev: DataTable.RowSelected):
        ev.stop()
        i = self.items[int(ev.row_key.value)]
        text = i["text"] or "(empty)"
        body = cap(text, 60_000, hint="")
        lexer = "json" if i["cat"] in ("tool definitions", "deferred tools", "tool calls") else None
        head = kv(("category", Text(i["cat"], style=CAT_STYLE[i["cat"]])), ("item", i["label"]),
                  ("where", i["where"]), ("size", f"≈ {fmt_tok(int(i['tokens']))} tokens · {len(text):,} chars"))
        self.app.push_screen(Detail(f"{i['cat']} · {i['label'][:60]}",
                                    Group(head, Rule(style="dim"), code(body, lexer) if lexer else Text(body))))

    def action_sort(self):
        self.grouped, self.by_size = False, not self.by_size
        self.fill()

    def action_group(self):
        self.grouped = not self.grouped
        self.fill()

    def action_close(self):
        self.dismiss()


def cap(text, n, hint=", v shows all"):
    return text if len(text) <= n else text[:n] + f"\n… (+{len(text) - n} chars{hint})"


def now_iso():
    return datetime.now().astimezone().isoformat()


def agent_order(s):
    return sorted(s.agents.values(), key=lambda a: a.start or "")


VERDICT_STYLE = {"used": ("✓", "bold green"), "partly": ("~", "bold yellow"), "ignored?": ("✗", "bold red"),
                 "not read yet": ("…", "yellow"), "nothing new": ("=", "dim"), "no report": ("∅", "dim"),
                 "running": ("●", "yellow")}


def verdict_text(u, long=False, short=False):
    icon, style = VERDICT_STYLE.get(u["verdict"], ("?", "dim"))
    pct = f" {u['score']:.0%}" if u["score"] is not None else ""
    if short:
        return Text(f"{icon}{pct}" if pct else f"{icon} {u['verdict']}", style=style)
    label = u["verdict"].upper() if long else u["verdict"]
    return Text(f"{icon} {label}{pct}", style=style)


class AgentFocus(ModalScreen):
    """tail -f of one subagent: brief, thinking, text, tool calls, results and report as they arrive."""
    BINDINGS = [("escape", "close", "close"), ("q", "close", "close"), ("f", "follow", "follow on/off"),
                ("v", "verbose", "full output"), ("b", "brief", "brief vs result"),
                ("left_square_bracket", "cycle(-1)", "prev agent"), ("right_square_bracket", "cycle(1)", "next agent")]

    def __init__(self, s, a):
        super().__init__()
        self.s, self.a = s, a
        self.n, self.verbose, self.marked = 0, False, False

    def compose(self) -> ComposeResult:
        with Vertical(id="focus", classes="dialog"):
            yield Static(id="fstatus")
            yield RichLog(id="flog", wrap=True, auto_scroll=True, min_width=40)

    def on_mount(self):
        self.reset()
        self.set_interval(0.5, self.pull)
        self.query_one("#flog").focus()

    def reset(self):
        self.query_one("#flog", RichLog).clear()
        self.n, self.marked = 0, False
        box = self.query_one("#focus")
        box.border_title = f"Focus · {self.a.desc[:70] or self.a.id}"
        box.border_subtitle = "f follow · v full output · b brief vs result · [ ] prev/next agent · Esc closes"
        self.pull()

    def pull(self):
        a, log = self.a, self.query_one("#flog", RichLog)
        for ev in a.events[self.n:]:
            log.write(self.render_event(*ev))
        self.n = len(a.events)
        if a.finished and not self.marked:
            log.write(Rule(f"finished {hhmm(a.end)}", style="green"))
            self.marked = True
        status = Text("✓ done", style="bold green") if a.finished else Text("● running", style="bold yellow")
        self.query_one("#fstatus", Static).update(Text.assemble(
            status, ("  ·  ", "dim"), (a.type or "agent", "cyan"), ("  ·  ", "dim"), a.model or "?",
            ("  ·  ctx ", "dim"), fmt_tok(a.context), ("  ·  tools ", "dim"), str(a.tools),
            ("  ·  ", "dim"), elapsed(a.start, a.end if a.finished else now_iso()),
            ("  ·  follow ", "dim"), ("on", "green") if log.auto_scroll else ("off", "yellow"),
            ("  ·  ", "dim"), ("full output" if self.verbose else "compact", "dim italic")))

    def render_event(self, ts, kind, data):
        when = Text(f"{hhmm(ts)}  ", style="dim")
        if kind == "brief":
            return Group(Rule("brief from the parent", style="cyan"),
                         Text(data if self.verbose else cap(data, 1500)), Rule(style="cyan"))
        if kind == "report":
            return Group(Rule("report handed back to the parent", style="green"), Markdown(data), Rule(style="green"))
        if kind == "text":
            return Group(when + Text("says", style="bold"), Markdown(data if self.verbose else cap(data, 3000)))
        if kind == "thinking":
            return when + Text("thinking  " + (data if self.verbose else cap(data, 400)), style="dim italic")
        if kind == "tool":
            name, short, inp, _ = data
            line = when + Text("→ ", style="cyan") + Text(name, style="bold cyan") + Text(f"  {short}")
            if self.verbose:
                return Group(line, code(json.dumps(inp, indent=2, ensure_ascii=False)[:5000], "json"))
            if name == "Bash" and inp.get("command") and inp.get("command") != short:
                line.append(f"\n           $ {inp['command'][:300]}", style="dim")
            return line
        if kind == "result":
            _, name, text, err = data
            lines = text.splitlines()
            head = Text("           ← ", style="dim") + (Text("ERROR", style="bold red") if err else Text("ok", style="green"))
            head.append(f"  {name} · {len(lines)} lines", style="dim")
            body = text if self.verbose else "\n".join(lines[:6]) + (f"\n… (+{len(lines) - 6} lines)" if len(lines) > 6 else "")
            return Group(head, Text(body, style="red" if err else "grey50"))
        # note: anything else the agent received mid-run
        if data.startswith("<system-reminder"):
            return when + Text(f"· system reminder ({len(data)} chars)", style="dim")
        return when + Text("· message in: ", style="magenta") + Text(data if self.verbose else cap(data, 600))

    def action_follow(self):
        log = self.query_one("#flog", RichLog)
        log.auto_scroll = not log.auto_scroll
        if log.auto_scroll:
            log.scroll_end(animate=False)
        self.pull()

    def action_verbose(self):
        self.verbose = not self.verbose
        self.reset()

    def action_cycle(self, step):
        order = agent_order(self.s)
        if len(order) > 1 and self.a in order:
            self.a = order[(order.index(self.a) + step) % len(order)]
            self.reset()

    def action_brief(self):
        self.app.push_screen(BriefResult(self.s, self.a))

    def action_close(self):
        self.dismiss()


class BriefResult(ModalScreen):
    """What the parent asked, what the agent returned, and whether the parent used it."""
    BINDINGS = [("escape", "close", "close"), ("q", "close", "close"),
                ("left_square_bracket", "cycle(-1)", "prev agent"), ("right_square_bracket", "cycle(1)", "next agent")]

    def __init__(self, s, a):
        super().__init__()
        self.s, self.a, self._sig = s, a, None

    def compose(self) -> ComposeResult:
        with Vertical(id="brdialog", classes="dialog"):
            yield Static(id="brhead")
            with Horizontal(id="brcols"):
                with VerticalScroll(classes="box", id="brbrief"):
                    yield Static(id="brbrieftext")
                with VerticalScroll(classes="box", id="brreport"):
                    yield Static(id="brreporttext")

    def on_mount(self):
        self.query_one("#brdialog").border_subtitle = "Tab switches pane · [ ] prev/next agent · Esc closes"
        self.query_one("#brbrief").border_title = "Brief (what the parent asked)"
        self.query_one("#brreport").border_title = "Result (what came back)"
        self.redraw()
        self.set_interval(1.0, self.redraw)
        self.query_one("#brreport").focus()

    def redraw(self):
        s, a = self.s, self.a
        report = s.report_of(a)
        u = s.usage(a)
        sig = (a.id, a.finished, len(report), u["verdict"], u["score"], a.tools, a.context)
        if sig == self._sig:
            return
        self._sig = sig
        self.query_one("#brdialog").border_title = f"Brief vs result · {a.desc[:70] or a.id}"
        words, files, asks = brief_hints(a.brief)
        head = Text()
        head.append_text(verdict_text(u, long=True))
        explain = {
            "running": "  the agent is still working",
            "no report": "  the agent finished without a report",
            "not read yet": "  the main thread has written nothing since the hand-back",
            "nothing new": "  the report holds no terms that weren't already in the brief",
        }.get(u["verdict"], f"  share of the report's new terms that show up in the main thread's next "
                            f"{u['window']} messages (until the next user prompt). A heuristic, not proof.")
        head.append(explain + "\n", style="dim")
        if u["used"]:
            head.append("used     ", style="dim")
            head.append("  ".join(t for t, _ in u["used"][:25]) + "\n", style="green")
        if u["unused"]:
            head.append("unused   ", style="dim")
            head.append("  ".join(t for t, _ in u["unused"][:25]) + "\n", style="grey50")
        head.append("brief    ", style="dim")
        head.append(f"{words} words · names {files} file{'s' * (files != 1)} · ")
        head.append("asks for a specific output" if asks else "doesn't say what to return",
                    style="" if asks else "yellow")
        head.append("\nresult   ", style="dim")
        head.append(f"{len(report.split())} words · ctx {fmt_tok(a.context)} · {a.tools} tools · "
                    f"{elapsed(a.start, a.end if a.finished else now_iso())}")
        if a.handed_back or s.handback.get(a.id):
            head.append(f" · handed back {hhmm(s.handback.get(a.id) or a.end)}", style="dim")
        self.query_one("#brhead", Static).update(head)
        self.query_one("#brbrieftext", Static).update(Text(a.brief or "(brief not recorded)"))
        self.query_one("#brreporttext", Static).update(
            Markdown(report) if report.strip() else Text("(no report yet)", style="dim italic"))

    def action_cycle(self, step):
        order = agent_order(self.s)
        if len(order) > 1 and self.a in order:
            self.a = order[(order.index(self.a) + step) % len(order)]
            self._sig = None
            self.redraw()

    def action_close(self):
        self.dismiss()


class Picker(ModalScreen):
    """Lists recent sessions. Dismisses with a Path, AUTO (follow newest) or None (cancel)."""
    BINDINGS = [("escape", "cancel", "back"), ("a", "toggle_all", "all projects"),
                ("h", "toggle_headless", "headless runs")]

    def __init__(self, app_args, can_cancel):
        super().__init__()
        self.args, self.can_cancel = app_args, can_cancel

    def compose(self) -> ComposeResult:
        with Vertical(id="picker", classes="dialog"):
            yield DataTable(id="ptable", cursor_type="row", zebra_stripes=True)
            yield Label(Text("Enter opens · a toggles current/all projects · h shows/hides headless `claude -p` runs · Esc goes back", style="dim"))

    def on_mount(self):
        self.load()

    def load(self):
        box = self.query_one("#picker")
        ag = self.args.agent
        ag_label = f"agent: {ag}" if ag != "auto" else "all agents"
        box.border_title = (f"Recent sessions ({ag_label}) · " + ("all projects" if self.args.all else "current project")
                            + (" · including headless runs" if self.args.headless else ""))
        t = self.query_one(DataTable)
        t.clear(columns=True)
        cols = ["agent", "when", "session"] + (["project"] if self.args.all else []) + ["last prompt"]
        t.add_columns(*cols)
        auto = [Text("all" if ag == "auto" else ag, style="magenta"), Text("⟳ newest", style="bold cyan"),
                Text("auto", style="dim")]
        auto += [""] * (len(cols) - len(auto) - 1) + [Text("follows the newest session of its agent", style="dim")]
        t.add_row(*auto, key=AUTO)
        files = list_sessions(self.args.all, self.args.cwd, self.args.list, self.args.headless, agent=ag)
        for f in files:
            ag_type = detect_agent_type(f)
            headless = ag_type == "claude" and is_headless(f)
            sid = Text(session_id_of(f)[:8]) + (Text(" -p", style="dim") if headless else Text(""))
            row = [Text(ag_type, style=f"bold {AGENT_COLORS.get(ag_type, 'white')}"),
                   datetime.fromtimestamp(mtime(f)).strftime("%m-%d %H:%M"), sid]
            if self.args.all:
                row.append(project_name_of(f)[-30:])
            row.append(Text(last_prompt_of(f)[:90] or "(no prompts)"))
            t.add_row(*row, key=str(f))
        if not files and not self.args.headless and ag in ("auto", "claude"):
            hidden = len(session_files(self.args.all, self.args.cwd, headless=True, agent=ag))
            if hidden:
                hint = [""] * (len(cols) - 1) + [Text(f"{hidden} headless `claude -p` runs hidden · h shows them",
                                                       style="dim italic")]
                t.add_row(*hint, key="__hint__")
        t.focus()

    def on_data_table_row_selected(self, ev: DataTable.RowSelected):
        ev.stop()
        k = ev.row_key.value
        if k == "__hint__":
            return self.action_toggle_headless()
        self.dismiss(AUTO if k == AUTO else Path(k))

    def action_toggle_headless(self):
        self.args.headless = not self.args.headless
        self.load()

    def action_toggle_all(self):
        self.args.all = not self.args.all
        self.load()

    def action_cancel(self):
        if self.can_cancel:
            self.dismiss(None)
        else:
            self.app.exit()


class XRay(App):
    TITLE = "Agent X-Ray"
    CSS = """
    #prompt, #ctx, #ctxbar { height: 1; padding: 0 1; }
    #ctx:hover, #ctxbar:hover { background: $boost; }
    #ctxbar { margin-bottom: 1; }
    #mid { height: 13; }
    .box { border: round $primary-darken-2; border-title-color: $text; border-title-style: bold; }
    .box:focus-within { border: round $accent; }
    #agentsbox { width: 3fr; }
    #skillsbox { width: 2fr; }
    #feedbox { height: 1fr; }
    DataTable { height: 1fr; }
    Picker, Detail, ContextDetail, AgentFocus, BriefResult { align: center middle; }
    #fstatus { height: 1; margin-bottom: 1; }
    #flog { height: 1fr; background: $surface; }
    #brhead { height: auto; max-height: 14; margin-bottom: 1; }
    #brcols { height: 1fr; }
    #brbrief, #brreport { width: 1fr; padding: 0 1; }
    .dialog { width: 92%; height: 88%; border: thick $accent; background: $surface; padding: 0 1;
              border-title-style: bold; border-subtitle-color: $text-muted; }
    #spark { height: 4; margin-bottom: 1; }
    """
    BINDINGS = [("q", "quit", "quit"), ("s", "pick", "sessions"), ("c", "context", "context"),
                ("1", "focus('agents')", "agents"), ("2", "focus('skills')", "skills"),
                ("3", "focus('feed')", "activity"), ("f", "focus_agent", "focus agent"),
                ("b", "brief", "brief vs result"), ("p", "pause", "pause"),
                ("r", "refresh", "refresh")]

    def __init__(self, args):
        super().__init__()
        self.animation_level = "none"  # live table updates must not restart 60 FPS transitions
        self.args = args
        self.session, self.follow, self.paused, self._sig = None, False, False, None
        self.rows = {}   # row key -> payload for the detail dialogs

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(id="prompt")
        yield Static(id="ctx")
        yield Static(id="ctxbar")
        with Horizontal(id="mid"):
            with Vertical(classes="box", id="agentsbox"):
                yield DataTable(id="agents", cursor_type="row", zebra_stripes=True)
            with Vertical(classes="box", id="skillsbox"):
                yield DataTable(id="skills", cursor_type="row", zebra_stripes=True)
        with Vertical(classes="box", id="feedbox"):
            yield DataTable(id="feed", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self):
        self.query_one("#agents", DataTable).add_columns("", "description", "type", "ctx", "tools", "used?", "last tool", "skills")
        self.query_one("#skills", DataTable).add_columns("time", "skill", "how", "who")
        self.query_one("#feed", DataTable).add_columns("time", "who", "tool", "detail", "")
        self.query_one("#feedbox").border_title = "Recent activity · Enter opens details"
        self.query_one("#feed").focus()
        if self.args.session:
            path = resolve_session(self.args.session, agent=self.args.agent)
            if not path:
                self.exit(message=f"Session {self.args.session} not found.")
                return
            self.open(path)
        elif self.args.latest:
            self.follow = True
            self.open_newest()
        else:
            self.push_screen(Picker(self.args, can_cancel=False), self.picked)
        self.set_interval(self.args.interval, self.tick)

    # ---- session handling ------------------------------------------------
    def picked(self, result):
        if result is None:
            return
        if result == AUTO:
            self.follow = True
            self.open_newest()
        else:
            self.follow = False
            self.open(result)

    def open_newest(self):
        path = newest_session(self.args.all, self.args.cwd, self.args.headless, agent=self.args.agent)
        if path:
            self.open(path)
        else:
            self.session = None
            self.sub_title = "waiting for a session…"

    def open(self, path):
        self.session = Session(path)
        self.session.update()
        self._sig = None
        self.refresh_view()

    def tick(self):
        if self.paused:
            return
        if self.follow:
            # with --agent auto, keep following the agent already on screen: activity in
            # another tool (e.g. a Cursor chat) must not yank the view away from this one
            agent = self.args.agent
            if agent == "auto" and self.session:
                agent = self.session.agent_type
            newest = newest_session(self.args.all, self.args.cwd, self.args.headless, agent=agent)
            cur = self.session.path if self.session else None
            if newest and newest != cur and (cur is None or born(newest) > born(cur)
                                             or mtime(newest) > mtime(cur) + 2):
                self.open(newest)
                self.notify(f"Following new session {session_id_of(newest)[:8]}")
                return
        if self.session:
            self.session.update()
            self.refresh_view()

    # ---- actions -----------------------------------------------------------
    def action_pick(self):
        self.push_screen(Picker(self.args, can_cancel=True), self.picked)

    def action_pause(self):
        self.paused = not self.paused
        self.notify("Paused" if self.paused else "Resumed")

    def action_refresh(self):
        """Hard reload the current session from disk (or the newest, if following)."""
        if self.follow:
            self.open_newest()
        elif self.session:
            self.open(self.session.path)
        else:
            self.open_newest()
        if self.session:
            self.notify(f"Refreshed · {self.session.id[:8]} · {len(self.session.feed)} activity")
        else:
            self.notify("No session to refresh", severity="warning")

    def action_focus(self, wid):
        self.query_one(f"#{wid}").focus()

    def limit(self):
        return self.args.limit or self.session.ctx_window or context_window(self.session.model, self.session.peak)

    def action_context(self):
        if self.session:
            self.push_screen(ContextDetail(self.session, self.limit()))

    def selected_agent(self, prefer_running):
        """The agent under the cursor in the Agents table; otherwise the newest (running) one."""
        s = self.session
        if not s or not s.agents:
            return None
        t = self.query_one("#agents", DataTable)
        if self.focused is t and t.row_count:
            payload = self.rows.get(t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value)
            if payload and payload[0] == "agent":
                return payload[1]
        order = agent_order(s)
        if prefer_running:
            running = [a for a in order if not a.finished]
            return (running or order)[-1]
        done = [a for a in order if a.finished]
        return (done or order)[-1]

    def action_focus_agent(self):
        a = self.selected_agent(prefer_running=True)
        if a:
            self.push_screen(AgentFocus(self.session, a))
        else:
            self.notify("No subagents in this session yet")

    def action_brief(self):
        a = self.selected_agent(prefer_running=False)
        if a:
            self.push_screen(BriefResult(self.session, a))
        else:
            self.notify("No subagents in this session yet")

    def on_click(self, ev):
        if ev.widget is not None and ev.widget.id in ("ctx", "ctxbar"):
            self.action_context()

    def on_data_table_row_selected(self, ev: DataTable.RowSelected):
        payload = self.rows.get(ev.row_key.value)
        if not payload or not self.session:
            return
        kind, data = payload
        if kind == "agent":
            self.push_screen(AgentFocus(self.session, data))
            return
        title, body = getattr(self, f"detail_{kind}")(data)
        self.push_screen(Detail(title, body))

    # ---- detail builders -----------------------------------------------------
    def detail_feed(self, entry):
        s = self.session
        # feed rows are (ts, who, tool, detail, tid, input[, seq])
        ts, who, name, short, tid, inp = entry[:6]
        parts = [kv(("when", hhmm(ts)), ("who", who), ("tool", Text(name, style="bold")),
                    ("summary", short), ("id", tid or "—")),
                 Rule("input", style="dim")]
        if name in ("Bash", "Shell") and isinstance(inp, dict) and inp.get("command"):
            parts.append(code(inp["command"], "bash"))
            rest = {k: v for k, v in inp.items() if k != "command"}
            if rest:
                parts.append(code(json.dumps(rest, indent=2, ensure_ascii=False), "json"))
        else:
            parts.append(code(json.dumps(inp, indent=2, ensure_ascii=False), "json"))
        parts += [Rule("result", style="dim"), result_block(s, tid)]
        return f"{name} · {short[:60]}", Group(*parts)

    def detail_skillcall(self, call):
        s = self.session
        ts, who, name, how, tid, args = call
        parts = [kv(("skill", Text(name, style="bold magenta")), ("when", hhmm(ts)), ("how", how),
                    ("who", who), ("arguments", args or "—"))]
        parts += self._skill_info(name)
        if tid:
            parts += [Rule("call result", style="dim"), result_block(s, tid)]
        return f"Skill · {name}", Group(*parts)

    def detail_skillname(self, data):
        name, note = data
        return f"Skill · {name}", Group(kv(("skill", Text(name, style="bold magenta")), ("event", note)),
                                        *self._skill_info(name))

    def _skill_info(self, name):
        s = self.session
        base = name.split(":")[-1]
        reads = s.skill_reads.get(base) or s.skill_reads.get(name)
        out = []
        if reads:
            out.append(kv(("files read", ", ".join(sorted(reads)))))
        md = find_skill_md(name, s.cwd or self.args.cwd)
        if md:
            text = md.read_text(errors="replace")
            lines = text.splitlines()
            out += [Rule(str(md).replace(str(Path.home()), "~"), style="dim"),
                    code("\n".join(lines[:150]) + (f"\n\n… (+{len(lines) - 150} lines)" if len(lines) > 150 else ""),
                         "markdown")]
        else:
            out.append(Text("SKILL.md not found locally (built-in skill or remote plugin).", style="dim italic"))
        return out

    # ---- drawing -----------------------------------------------------------
    def fill(self, tid, rows):
        """Rebuild a table. A cursor on row 0 stays on top (so new rows show up); a cursor
        the user moved down stays on the same item while rows are added above it."""
        t = self.query_one(f"#{tid}", DataTable)
        keep = None
        if t.row_count and t.cursor_row > 0:
            keep = t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value
        t.clear()
        for key, cells, payload in rows:
            self.rows[key] = payload
            t.add_row(*cells, key=key)
        if keep is not None:
            try:
                t.move_cursor(row=t.get_row_index(keep), animate=False)
            except Exception:
                pass

    def refresh_view(self):
        s = self.session
        limit = self.limit()
        mode = "following newest" if self.follow else "pinned session"
        self.sub_title = f"[{s.agent_type.upper()}] {s.id[:8]} · {project_name_of(s.path)[-40:]} · {mode}" + (" · PAUSED" if self.paused else "")

        self.query_one("#prompt", Static).update(
            Text.assemble(("last prompt: ", "dim"), s.last_prompt or "—"))
        frac = s.context / limit if limit else 0
        color = "green" if frac < 0.5 else "yellow" if frac < 0.8 else "red"
        self.query_one("#ctx", Static).update(Text.assemble(
            ("Context ", "bold"), (f"{fmt_tok(s.context)} / {fmt_tok(limit)} ({frac:.0%})", f"bold {color}"),
            (f"   peak {fmt_tok(s.peak)} · total output {fmt_tok(s.out_tokens)} · "
             f"compactions {s.compactions} · model {s.model or '?'}   ", "dim"), ("[c] details", "dim italic")))
        barw = max(10, self.query_one("#ctxbar").size.width - 2)
        n = int(round(max(0.0, min(1.0, frac)) * barw))
        self.query_one("#ctxbar", Static).update(
            Text.assemble(("█" * n, color), ("░" * (barw - n), "grey37")))

        running = [a for a in s.agents.values() if not a.finished]
        done = [a for a in s.agents.values() if a.finished]
        self.query_one("#agentsbox").border_title = (
            f"[1] Agents · launched {s.agent_calls} · running {len(running)} · finished {len(done)}"
            " · Enter/f focus · b brief vs result")
        self.query_one("#skillsbox").border_title = (
            f"[2] Skills · available {s.skills_available} · invoked {len(s.skill_calls)}"
            + (f" · new {len(s.skills_added)}" if s.skills_added else ""))
        self.query_one("#feedbox").border_title = "[3] Recent activity · newest first · Enter opens details"

        newest = s.feed[-1] if s.feed else None  # (ts, who, tool, detail, tid, input, seq)
        sig = (s.id, s.agent_calls, tuple((a.id, a.finished, a.tools, a.context, a.desc, tuple(a.skills)) for a in s.agents.values()),
               len(s.skill_calls), len(s.skills_added), sum(map(len, s.skill_reads.values())),
               len(s.feed),
               (newest[0], newest[2], newest[4], newest[6]) if newest else None,
               len(s.results), len(s.main_out), len(s.prompt_ts))
        if sig == self._sig:
            return
        self._sig = sig
        self.rows = {}

        show = sorted(running, key=lambda a: a.start, reverse=True) + sorted(done, key=lambda a: a.start, reverse=True)
        self.fill("agents", [
            (f"ag:{a.id}",
             (Text("● running", style="bold yellow") if not a.finished else Text("✓ done", style="green"),
              Text(a.desc[:40]), Text(a.type, style="dim"), fmt_tok(a.context), str(a.tools),
              verdict_text(s.usage(a), short=True) if a.finished else Text(""), Text(a.last_tool[:40], style="dim"), Text(",".join(dict.fromkeys(a.skills)), style="magenta")),
             ("agent", a)) for a in show])

        rows = []
        for i, call in reversed(list(enumerate(s.skill_calls))):
            ts, who, name, how = call[:4]
            rows.append((f"sc:{i}", (hhmm(ts), Text(name, style="magenta"), Text(how, style="dim"), Text(who, style="dim")),
                         ("skillcall", call)))
        for i, (ts, name) in reversed(list(enumerate(s.skills_added))):
            rows.append((f"sa:{i}", (hhmm(ts), Text("+ " + name, style="cyan"), Text("added", style="dim"), ""),
                         ("skillname", (name, f"added to listing at {hhmm(ts)}"))))
        for k, v in s.skill_reads.items():
            rows.append((f"sr:{k}", ("", Text(k, style="magenta"), Text("read " + ", ".join(sorted(v)), style="dim"), ""),
                         ("skillname", (k, "skill files read"))))
        self.fill("skills", rows)

        rows = []
        # Newest first. _tool keeps the feed sorted by (time, seq); seq breaks ties when
        # Cursor stamps many tools with the same minute, and keys rows stably.
        for entry in s.feed[::-1][:200]:
            ts, who, name, detail, tid, _, seq = entry
            res = s.results.get(tid)
            st = Text("…", style="yellow") if res is None else Text("✗", style="bold red") if res[2] else Text("✓", style="green")
            rows.append((f"fd:{seq}",
                         (hhmm(ts), Text(who, style="dim" if who == "main" else "cyan"), Text(name, style="bold"),
                          Text(detail[:120]), st), ("feed", entry)))
        self.fill("feed", rows)


def main():
    ap = argparse.ArgumentParser(description="Live X-ray of AI coding agent sessions (Claude Code, Codex, Cursor, AGY).")
    ap.add_argument("--session", help="session id (or path to the .jsonl)")
    ap.add_argument("--agent", choices=["auto", "claude", "codex", "cursor", "agy"], default="auto",
                    help="target agent type (default: auto)")
    ap.add_argument("--all", action="store_true", help="list/follow sessions of every project")
    ap.add_argument("--headless", action="store_true",
                    help="also list/follow headless `claude -p` / SDK runs (hidden by default)")
    ap.add_argument("--cwd", default=os.getcwd(), help="project directory (default: current directory)")
    ap.add_argument("--limit", type=int, default=0, help="context window for the %% bar (default: from the model, 200k or 1M)")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--once", action="store_true", help="print one plain-text snapshot and exit")
    ap.add_argument("--latest", "-l", action="store_true", help="skip the menu and follow the newest session")
    ap.add_argument("--list", type=int, default=15, help="how many sessions the menu shows (default 15)")
    args = ap.parse_args()

    if args.once or not sys.stdout.isatty():
        path = resolve_session(args.session, agent=args.agent) if args.session else newest_session(args.all, args.cwd, args.headless, agent=args.agent)
        if not path:
            sys.exit("No interactive session found. Use --all, --agent, --headless or --session ID.")
        s = Session(path)
        s.update()
        print(render(s, args.limit))
        return
    XRay(args).run()


if __name__ == "__main__":
    main()
