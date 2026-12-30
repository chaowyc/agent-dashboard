"""Zero-token local AGY transcript parser & Turn Mini-Map extractor for mobile Feishu cards."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .terminal_ctl import redact_secrets

_DEFAULT_CLI_DIR = os.path.expanduser("~/.gemini/antigravity-cli")
_DEFAULT_DESKTOP_DIR = os.path.expanduser("~/.gemini/antigravity")

_TRUNCATED_MARKER_RE = re.compile(r"\[?\.\.\.\s*truncated[^\]]*\]?", re.IGNORECASE)
_XML_BLOCK_RE = re.compile(r"<([A-Za-z0-9_:-]+)[^>]*>.*?</\1>", re.DOTALL)
_MD_FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(file://[^)]+\)")
_MD_CONV_LINK_RE = re.compile(r"\[([^\]]+)\]\(conversation://[^)]+\)")

_STRIP_WRAPPER_TAGS = (
    "ADDITIONAL_METADATA",
    "CRITICAL_INSTRUCTIONS",
    "CONVERSATION_SUMMARIES",
    "CONTEXT_SUMMARY",
    "USER_SETTINGS_CHANGE",
    "identity",
    "terminal_sandbox",
    "skills",
    "guidelines",
    "communication_style",
    "cli_overrides",
    "user_information",
)

_EDIT_TOOLS = frozenset({"edit_file", "multi_edit_file", "replace_file_content"})
_WRITE_TOOLS = frozenset({"write_file", "write_to_file", "create_file"})
_READ_TOOLS = frozenset({"read_file", "view_file", "view_file_outline", "view_code_item"})
_CMD_TOOLS = frozenset({"run_command", "run_shell", "command_status"})
_SEARCH_TOOLS = frozenset({"search_web", "grep_search", "find_by_name", "read_url_content"})
_SUBAGENT_TOOLS = frozenset({"invoke_subagent", "swarm", "manage_subagents", "send_message"})

_TRIVIAL_CLI_CMDS = frozenset({
    "exit",
    "quit",
    "/exit",
    "/quit",
    "/hooks",
    "/status",
    "/help",
    "/clear",
    "/model",
    "/feedback",
})
_TRIVIAL_ACK_CMDS = frozenset({
    "可以",
    "好的",
    "好",
    "行",
    "嗯",
    "继续",
    "ok",
    "yes",
    "y",
    "sure",
    "go",
    "go ahead",
    "继续执行",
    "同意",
    "确认",
    "收到",
})
_TRANSIENT_RETRY_RE = re.compile(
    r"(?:attempt\s+\d+|RESOURCE_EXHAUSTED|stream\s+idle\s+timeout|rate\s+limit|overloaded|503|429|temporarily\s+unavailable|retry(?:ing)?\s+in)",
    re.IGNORECASE,
)


def _normalize_cmd_token(text: str) -> str:
    return (text or "").strip().lower().strip("。.！!？?、,， ")


def _is_trivial_cli_prompt(text: str) -> bool:
    norm = _normalize_cmd_token(text)
    if not norm:
        return True
    first = norm.split()[0] if norm.split() else norm
    return norm in _TRIVIAL_CLI_CMDS or first in {"/hooks", "/exit", "/quit", "/feedback", "/status", "/help"}


def _is_trivial_ack_prompt(text: str) -> bool:
    norm = _normalize_cmd_token(text)
    if not norm:
        return True
    return norm in _TRIVIAL_ACK_CMDS

# LaTeX -> Unicode mobile beautification tables (0 extra tokens)
_LATEX_SYMBOLS: Dict[str, str] = {
    "alpha": "α",
    "beta": "β",
    "gamma": "γ",
    "delta": "δ",
    "epsilon": "ϵ",
    "varepsilon": "ε",
    "zeta": "ζ",
    "eta": "η",
    "theta": "θ",
    "vartheta": "ϑ",
    "iota": "ι",
    "kappa": "κ",
    "lambda": "λ",
    "mu": "μ",
    "nu": "ν",
    "xi": "ξ",
    "pi": "π",
    "varpi": "ϖ",
    "rho": "ρ",
    "varrho": "ϱ",
    "sigma": "σ",
    "varsigma": "ς",
    "tau": "τ",
    "upsilon": "υ",
    "phi": "ϕ",
    "varphi": "φ",
    "chi": "χ",
    "psi": "ψ",
    "omega": "ω",
    "Gamma": "Γ",
    "Delta": "Δ",
    "Theta": "Θ",
    "Lambda": "Λ",
    "Xi": "Ξ",
    "Pi": "Π",
    "Sigma": "Σ",
    "Upsilon": "Υ",
    "Phi": "Φ",
    "Psi": "Ψ",
    "Omega": "Ω",
    "sum": "∑",
    "prod": "∏",
    "coprod": "∐",
    "int": "∫",
    "iint": "∬",
    "iiint": "∭",
    "oint": "∮",
    "partial": "∂",
    "nabla": "∇",
    "infty": "∞",
    "pm": "±",
    "mp": "∓",
    "times": "×",
    "cdot": "·",
    "bullet": "•",
    "div": "÷",
    "ast": "*",
    "star": "⋆",
    "circ": "∘",
    "oplus": "⊕",
    "otimes": "⊗",
    "odot": "⊙",
    "le": "≤",
    "leq": "≤",
    "ge": "≥",
    "geq": "≥",
    "ne": "≠",
    "neq": "≠",
    "approx": "≈",
    "simeq": "≃",
    "cong": "≅",
    "equiv": "≡",
    "sim": "∼",
    "propto": "∝",
    "ll": "≪",
    "gg": "≫",
    "in": "∈",
    "notin": "∉",
    "ni": "∋",
    "subset": "⊂",
    "subseteq": "⊆",
    "supset": "⊃",
    "supseteq": "⊇",
    "nsubseteq": "⊈",
    "cup": "∪",
    "cap": "∩",
    "setminus": "∖",
    "emptyset": "∅",
    "varnothing": "∅",
    "forall": "∀",
    "exists": "∃",
    "nexists": "∄",
    "neg": "¬",
    "lnot": "¬",
    "land": "∧",
    "wedge": "∧",
    "lor": "∨",
    "vee": "∨",
    "implies": "⇒",
    "Rightarrow": "⇒",
    "Leftarrow": "⇐",
    "iff": "⇔",
    "Leftrightarrow": "⇔",
    "to": "→",
    "rightarrow": "→",
    "leftarrow": "←",
    "leftrightarrow": "↔",
    "mapsto": "↦",
    "uparrow": "↑",
    "downarrow": "↓",
    "dots": "…",
    "cdots": "⋯",
    "ldots": "…",
    "vdots": "⋮",
    "ddots": "⋱",
    "langle": "⟨",
    "rangle": "⟩",
    "lceil": "⌈",
    "rceil": "⌉",
    "lfloor": "⌊",
    "rfloor": "⌋",
    "parallel": "‖",
    "perp": "⊥",
    "angle": "∠",
    "degree": "°",
    "top": "⊤",
    "bot": "⊥",
    "ell": "ℓ",
    "hbar": "ℏ",
    "Re": "ℜ",
    "Im": "ℑ",
    "aleph": "ℵ",
    "quad": "  ",
    "qquad": "    ",
    ",": " ",
    ";": " ",
    ":": " ",
    "!": "",
    "%": "%",
    "&": "&",
    "|": "‖",
    "{": "{",
    "}": "}",
}
_BLACKBOARD_MAP: Dict[str, str] = {
    "R": "ℝ",
    "N": "ℕ",
    "Z": "ℤ",
    "Q": "ℚ",
    "C": "ℂ",
    "E": "𝔼",
    "P": "ℙ",
    "F": "𝔽",
    "H": "ℍ",
}
_SUP_MAP: Dict[str, str] = {
    "0": "⁰",
    "1": "¹",
    "2": "²",
    "3": "³",
    "4": "⁴",
    "5": "⁵",
    "6": "⁶",
    "7": "⁷",
    "8": "⁸",
    "9": "⁹",
    "+": "⁺",
    "-": "⁻",
    "=": "⁼",
    "(": "⁽",
    ")": "⁾",
    "n": "ⁿ",
    "i": "ⁱ",
    "k": "ᵏ",
    "T": "ᵀ",
    "*": "⁎",
}
_SUB_MAP: Dict[str, str] = {
    "0": "₀",
    "1": "₁",
    "2": "₂",
    "3": "₃",
    "4": "₄",
    "5": "₅",
    "6": "₆",
    "7": "₇",
    "8": "₈",
    "9": "₉",
    "+": "₊",
    "-": "₋",
    "=": "₌",
    "(": "₍",
    ")": "₎",
    "a": "ₐ",
    "e": "ₑ",
    "h": "ₕ",
    "i": "ᵢ",
    "j": "ⱼ",
    "k": "ₖ",
    "l": "ₗ",
    "m": "ₘ",
    "n": "ₙ",
    "o": "ₒ",
    "p": "ₚ",
    "r": "ᵣ",
    "s": "ₛ",
    "t": "ₜ",
    "u": "ᵤ",
    "v": "ᵥ",
    "x": "ₓ",
}
_ACCENT_COMBINING: Dict[str, str] = {
    "hat": "\u0302",
    "widehat": "\u0302",
    "bar": "\u0304",
    "overline": "\u0304",
    "tilde": "\u0303",
    "widetilde": "\u0303",
    "vec": "\u20d7",
    "dot": "\u0307",
}
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_INLINE_DOLLAR_RE = re.compile(r"(?<!\\)\$([^\$\n]{1,240}?)(?<!\\)\$")
_FENCE_OPEN_RE = re.compile(r"^\s*```([^\n]*)$")
_FENCE_CLOSE_RE = re.compile(r"^\s*```\s*$")


def _clip(text: str, limit: int) -> str:
    s = (text or "").strip()
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    if limit <= 1:
        return s[:limit]
    return s[: limit - 1].rstrip() + "…"


def _parse_iso_epoch(ts: str) -> int:
    if not ts:
        return 0
    try:
        if ts.endswith("Z"):
            dt = datetime.fromisoformat(ts[:-1] + "+00:00")
        else:
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _fmt_hhmm(ep: int) -> str:
    if not ep:
        return "--:--"
    try:
        return datetime.fromtimestamp(int(ep)).strftime("%H:%M")
    except Exception:
        return "--:--"


def _decode_arg(raw_val: Any) -> Any:
    if not isinstance(raw_val, str):
        return raw_val
    s = raw_val.strip()
    if len(s) >= 2 and (
        (s[0] == '"' and s[-1] == '"')
        or (s[0] == "[" and s[-1] == "]")
        or (s[0] == "{" and s[-1] == "}")
    ):
        try:
            return json.loads(s)
        except Exception:
            if s[0] == '"' and s[-1] == '"':
                return s[1:-1]
    return raw_val


def _consume_tex_arg(s: str, pos: int) -> Tuple[Optional[str], int]:
    """Consume a `{...}` balanced brace group or single token at `pos`."""
    n = len(s)
    i = pos
    while i < n and s[i].isspace():
        i += 1
    if i >= n:
        return None, pos
    if s[i] == "{":
        depth = 0
        start = i + 1
        j = i
        while j < n:
            ch = s[j]
            if ch == "\\" and j + 1 < n:
                j += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return s[start:j], j + 1
            j += 1
        return None, pos
    # Single char token
    return s[i], i + 1


def _replace_tex_1arg(s: str, cmd: str, transform: Any) -> str:
    pat = re.compile(rf"\\{re.escape(cmd)}(?![A-Za-z])")
    out: List[str] = []
    idx = 0
    while True:
        m = pat.search(s, idx)
        if not m:
            out.append(s[idx:])
            break
        out.append(s[idx : m.start()])
        arg, end_pos = _consume_tex_arg(s, m.end())
        if arg is None:
            out.append(m.group(0))
            idx = m.end()
        else:
            out.append(transform(arg))
            idx = end_pos
    return "".join(out)


def _replace_tex_2args(s: str, cmd: str, transform: Any) -> str:
    pat = re.compile(rf"\\{re.escape(cmd)}(?![A-Za-z])")
    out: List[str] = []
    idx = 0
    while True:
        m = pat.search(s, idx)
        if not m:
            out.append(s[idx:])
            break
        out.append(s[idx : m.start()])
        arg1, p1 = _consume_tex_arg(s, m.end())
        if arg1 is None:
            out.append(m.group(0))
            idx = m.end()
            continue
        arg2, p2 = _consume_tex_arg(s, p1)
        if arg2 is None:
            out.append(m.group(0))
            idx = m.end()
            continue
        out.append(transform(arg1, arg2))
        idx = p2
    return "".join(out)


def _latex_expr_to_unicode(expr: str) -> str:
    """Convert a LaTeX math expression into clean, readable Unicode for mobile Feishu."""
    s = (expr or "").strip()
    if not s:
        return ""
    s = re.sub(r"\\(?:left|right|big|Big|bigg|Bigg|displaystyle|textstyle)(?![A-Za-z])", "", s)
    s = re.sub(r"\\begin\{(?:aligned|align\*?|gather\*?|cases|bmatrix|pmatrix)\}", "", s)
    s = re.sub(r"\\end\{(?:aligned|align\*?|gather\*?|cases|bmatrix|pmatrix)\}", "", s)
    s = s.replace(r"\\", "; ")

    def _fmt_frac(a: str, b: str) -> str:
        ca = a.strip()
        cb = b.strip()
        simple_a = bool(re.fullmatch(r"[A-Za-z0-9α-ωΑ-Ω₀-₉⁰-⁹]+", ca))
        simple_b = bool(re.fullmatch(r"[A-Za-z0-9α-ωΑ-Ω₀-₉⁰-⁹]+", cb))
        lhs = ca if simple_a else f"({ca})"
        rhs = cb if simple_b else f"({cb})"
        return f"{lhs}/{rhs}"

    def _fmt_sqrt(a: str) -> str:
        ca = a.strip()
        if re.fullmatch(r"[A-Za-z0-9α-ωΑ-Ω]", ca):
            return f"√{ca}"
        return f"√({ca})"

    def _fmt_accent(cmd_name: str, a: str) -> str:
        ca = a.strip()
        comb = _ACCENT_COMBINING.get(cmd_name, "")
        if comb and len(ca) == 1:
            return ca + comb
        return f"{cmd_name}({ca})"

    # Iterate inside-out to resolve nested fractions/roots/text wrappers cleanly
    for _ in range(4):
        prev = s
        for tcmd in ("text", "textrm", "mathrm", "mathbf", "textbf", "textit", "mathsf", "texttt", "operatorname"):
            s = _replace_tex_1arg(s, tcmd, lambda a: a.strip())
        s = _replace_tex_1arg(s, "mathbb", lambda a: "".join(_BLACKBOARD_MAP.get(ch, ch) for ch in a.strip()))
        s = _replace_tex_1arg(s, "mathcal", lambda a: a.strip())
        for acmd in _ACCENT_COMBINING:
            s = _replace_tex_1arg(s, acmd, lambda a, c=acmd: _fmt_accent(c, a))
        for fcmd in ("frac", "dfrac", "tfrac", "cfrac"):
            s = _replace_tex_2args(s, fcmd, _fmt_frac)
        s = _replace_tex_2args(s, "binom", lambda a, b: f"C({a.strip()}, {b.strip()})")
        s = _replace_tex_1arg(s, "sqrt", _fmt_sqrt)
        if s == prev:
            break

    # Replace LaTeX symbol & operator commands
    def _sym_sub(m: re.Match) -> str:
        name = m.group(1)
        if name in _LATEX_SYMBOLS:
            val = _LATEX_SYMBOLS[name]
            # Avoid gluing two identifier tokens without a space if val is empty
            return val
        return m.group(0)

    s = re.sub(r"\\([A-Za-z]+|[,;:!%\|&{}])", _sym_sub, s)

    # Convert superscripts (^) and subscripts (_)
    def _apply_scripts(txt: str) -> str:
        out: List[str] = []
        i = 0
        n = len(txt)
        while i < n:
            ch = txt[i]
            if ch in ("^", "_") and i + 1 < n:
                arg, nxt = _consume_tex_arg(txt, i + 1)
                if arg is not None:
                    compact = arg.strip().replace(" ", "")
                    tbl = _SUP_MAP if ch == "^" else _SUB_MAP
                    if compact and all(c in tbl for c in compact):
                        out.append("".join(tbl[c] for c in compact))
                    elif ch == "^":
                        out.append(f"^({arg.strip()})")
                    else:
                        inner_s = arg.strip()
                        if re.fullmatch(r"[A-Za-z0-9α-ωΑ-Ω]+", inner_s):
                            out.append(f"_{inner_s}")
                        else:
                            out.append(f"_({inner_s})")
                    i = nxt
                    continue
            out.append(ch)
            i += 1
        return "".join(out)

    s = _apply_scripts(s)
    # Clean leftover single math grouping braces while preserving set braces only if helpful
    s = s.replace("{", "").replace("}", "")
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def _looks_like_inline_math(inner: str) -> bool:
    """Distinguish `$x^2$` / `$\alpha$` / `$O(n)$` from currency `$50` or `$12.50`."""
    s = (inner or "").strip()
    if not s or len(inner) != len(inner.strip()):
        # Standard LaTeX `$ x $` rarely has leading/trailing space when someone means `$5 and $10`
        if s and not any(tok in s for tok in ("\\", "^", "_", "=", "<", ">", "+", "*", "{", "}")):
            return False
    if re.fullmatch(r"[0-9][0-9,._]*(?:\s*(?:to|-|and|or)\s*\$?[0-9][0-9,._]*)?", s, re.IGNORECASE):
        return False
    if any(ch in s for ch in ("\\", "^", "_", "{", "}", "=", "<", ">", "+", "*", "|")):
        return True
    if re.fullmatch(r"[A-Za-z](?:\([A-Za-z0-9,+\-*/\s]+\))?", s):
        return True
    if re.fullmatch(r"[A-Za-z]+\([A-Za-z0-9,+\-*/\s]+\)", s):
        return True
    return False


def _convert_tables_for_mobile(prose: str) -> str:
    """Turn GFM pipe tables into clean mobile bullets for Feishu v1 markdown."""
    lines = prose.splitlines()
    out: List[str] = []
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        if (
            i + 1 < n
            and "|" in ln
            and _TABLE_SEP_RE.match(lines[i + 1])
            and not ln.lstrip().startswith("```")
        ):
            headers = [c.strip().strip("*") for c in ln.strip().strip("|").split("|")]
            j = i + 2
            rows: List[List[str]] = []
            while j < n and "|" in lines[j] and lines[j].strip() and not lines[j].lstrip().startswith("```"):
                cells = [c.strip() for c in lines[j].strip().strip("|").split("|")]
                rows.append(cells)
                j += 1
            if rows:
                for row in rows:
                    pairs: List[str] = []
                    for c_idx, val in enumerate(row):
                        if not val:
                            continue
                        hdr = headers[c_idx] if c_idx < len(headers) else ""
                        pairs.append(f"**{hdr}:** {val}" if hdr else val)
                    if pairs:
                        out.append("• " + "  ·  ".join(pairs))
                i = j
                continue
        out.append(ln)
        i += 1
    return "\n".join(out)


def _beautify_prose_segment(segment: str) -> str:
    """Beautify non-fenced markdown: tables + LaTeX equations outside inline code spans."""
    if not segment:
        return ""
    s = _convert_tables_for_mobile(segment)
    # Protect inline `...` code spans while converting LaTeX around them
    parts = re.split(r"(`[^`\n]+`)", s)
    rendered: List[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            rendered.append(part)
            continue
        p = part
        # Display math $$...$$ and \[...\]
        def _repl_display(m: re.Match) -> str:
            conv = _latex_expr_to_unicode(m.group(1))
            if not conv:
                return ""
            if "\n" in m.group(0) or len(conv) > 24:
                return f"\n> 📐 {conv}\n"
            return conv

        p = re.sub(r"(?<!\\)\$\$(.+?)(?<!\\)\$\$", _repl_display, p, flags=re.DOTALL)
        p = re.sub(r"\\\[(.+?)\\\]", _repl_display, p, flags=re.DOTALL)
        p = re.sub(r"\\\((.+?)\\\)", lambda m: _latex_expr_to_unicode(m.group(1)), p, flags=re.DOTALL)

        def _repl_inline(m: re.Match) -> str:
            inner = m.group(1)
            if not _looks_like_inline_math(inner):
                return m.group(0)
            return _latex_expr_to_unicode(inner)

        p = _INLINE_DOLLAR_RE.sub(_repl_inline, p)
        rendered.append(p)
    return "".join(rendered)


def beautify_mobile_markdown(raw_text: str, *, shrink_code_over: int = 0) -> str:
    """Format code blocks cleanly and render LaTeX / GFM tables nicely for mobile Feishu."""
    if not raw_text:
        return ""
    lines = str(raw_text).splitlines()
    out_chunks: List[str] = []
    prose_buf: List[str] = []
    code_buf: List[str] = []
    code_lang = ""
    in_fence = False

    def _flush_prose() -> None:
        if prose_buf:
            out_chunks.append(_beautify_prose_segment("\n".join(prose_buf)))
            prose_buf.clear()

    def _flush_fence() -> None:
        header = f"```{code_lang}" if code_lang else "```"
        body = "\n".join(code_buf)
        if shrink_code_over > 0 and len(body) > shrink_code_over:
            keep_head = max(80, int(shrink_code_over * 0.45))
            keep_tail = max(80, int(shrink_code_over * 0.45))
            body = body[:keep_head].rstrip() + "\n…(已精简中间代码)…\n" + body[-keep_tail:].lstrip()
        out_chunks.append(f"{header}\n{body}\n```" if body else f"{header}\n```")
        code_buf.clear()

    for ln in lines:
        if not in_fence:
            m_open = _FENCE_OPEN_RE.match(ln)
            if m_open:
                _flush_prose()
                in_fence = True
                code_lang = m_open.group(1).strip()
                continue
            prose_buf.append(ln)
        else:
            if _FENCE_CLOSE_RE.match(ln):
                in_fence = False
                _flush_fence()
                code_lang = ""
                continue
            code_buf.append(ln)

    if in_fence:
        # Auto-close unclosed trailing fence so card Markdown stays intact
        _flush_fence()
    _flush_prose()
    return "\n".join(out_chunks)


def clip_markdown_preserving_fences(text: str, limit: int, suffix: str = "\n\n…(完整内容已在手机端精简)") -> str:
    """Clip Markdown cleanly without leaving an unclosed triple-backtick code block."""
    s = (text or "").strip()
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    cut = s[:limit]
    nl = cut.rfind("\n\n")
    if nl >= int(limit * 0.55):
        head = cut[:nl].rstrip()
    else:
        head = _clip(cut, limit)
    # Count ``` fences on line starts; close if odd
    fence_cnt = sum(1 for ln in head.splitlines() if ln.lstrip().startswith("```"))
    if fence_cnt % 2 == 1:
        head = head.rstrip() + "\n```"
    return (head + suffix).strip()


def clean_user_prompt_text(raw_content: str, limit: int = 700) -> Tuple[str, str]:
    """Return (multiline_prompt, single_line_label) stripping internal XML wrappers."""
    if not raw_content:
        return "", ""
    s = str(raw_content)

    matches = re.findall(
        r"<USER_REQUEST>\s*(.*?)\s*(?:</USER_REQUEST>|$)",
        s,
        flags=re.DOTALL,
    )
    candidate = ""
    for m_txt in reversed(matches):
        cm = m_txt.strip()
        if cm:
            candidate = cm
            break

    if not candidate:
        stripped = s
        for tag in _STRIP_WRAPPER_TAGS:
            stripped = re.sub(
                rf"<{tag}[^>]*>.*?(?:</{tag}>|$)",
                "",
                stripped,
                flags=re.DOTALL | re.IGNORECASE,
            )
        stripped = _XML_BLOCK_RE.sub(" ", stripped)
        candidate = stripped.strip()

    candidate = re.sub(
        r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|CONTEXT_SUMMARY|USER_SETTINGS_CHANGE)[^>]*>",
        " ",
        candidate,
    )
    candidate = _TRUNCATED_MARKER_RE.sub(" ", candidate)
    candidate = redact_secrets(candidate)

    lines = [ln.rstrip() for ln in candidate.splitlines()]
    compact_lines: List[str] = []
    prev_blank = False
    for ln in lines:
        if not ln.strip():
            if compact_lines and not prev_blank:
                compact_lines.append("")
            prev_blank = True
        else:
            compact_lines.append(ln.strip())
            prev_blank = False
    while compact_lines and not compact_lines[-1]:
        compact_lines.pop()

    multiline = "\n".join(compact_lines).strip()
    multiline = beautify_mobile_markdown(multiline, shrink_code_over=0)
    single = " ".join(ln for ln in compact_lines if ln).strip()
    single = beautify_mobile_markdown(single, shrink_code_over=0)
    return _clip(multiline, limit), _clip(single, 42)


def clean_markdown_for_mobile(
    raw_text: str,
    limit: int = 1500,
    code_limit: int = 360,
) -> str:
    """Format assistant Markdown reply cleanly for iPhone Feishu card viewing."""
    if not raw_text:
        return ""
    s = str(raw_text).strip()
    s = _TRUNCATED_MARKER_RE.sub("", s)
    # Turn desktop file:/// links into clean inline file labels
    s = _MD_FILE_LINK_RE.sub(lambda m: f"`{m.group(1)}`", s)
    s = _MD_CONV_LINK_RE.sub(r"\1", s)
    s = redact_secrets(s)
    s = beautify_mobile_markdown(s, shrink_code_over=code_limit)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return clip_markdown_preserving_fences(s, limit, suffix="\n\n…(完整回复较长，已在手机端精简)")


def resolve_transcript_paths(
    conversation_id: str,
    *,
    cli_dir: str = _DEFAULT_CLI_DIR,
    desktop_dir: str = _DEFAULT_DESKTOP_DIR,
) -> Tuple[str, str]:
    """Return (transcript_jsonl_path, transcript_full_jsonl_path) if present."""
    cid = str(conversation_id or "").strip()
    if not cid or "/" in cid or ".." in cid:
        return "", ""
    for base in (cli_dir, desktop_dir):
        if not base:
            continue
        logs_dir = os.path.join(base, "brain", cid, ".system_generated", "logs")
        tp = os.path.join(logs_dir, "transcript.jsonl")
        if os.path.isfile(tp):
            tp_full = os.path.join(logs_dir, "transcript_full.jsonl")
            return tp, (tp_full if os.path.isfile(tp_full) else "")
    return "", ""


def _read_full_lines(full_path: str, target_indices: set) -> Dict[int, Dict[str, Any]]:
    if not full_path or not target_indices or not os.path.isfile(full_path):
        return {}
    out: Dict[int, Dict[str, Any]] = {}
    max_idx = max(target_indices)
    try:
        with open(full_path, "rb") as f:
            for idx, raw_ln in enumerate(f):
                if idx in target_indices:
                    s = raw_ln.strip()
                    if s:
                        try:
                            obj = json.loads(s)
                            if isinstance(obj, dict):
                                out[idx] = obj
                        except Exception:
                            pass
                    if len(out) >= len(target_indices):
                        break
                if idx > max_idx:
                    break
    except OSError:
        pass
    return out


def _describe_tool_call(tc: Dict[str, Any]) -> Tuple[str, str, str]:
    """Return (category, label, artifact_key) for one tool_call dict."""
    name = str(tc.get("name") or "").strip()
    raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    args = {k: _decode_arg(v) for k, v in raw_args.items()}

    if name in _EDIT_TOOLS:
        p = str(args.get("Path") or args.get("TargetFile") or args.get("path") or "").strip()
        fn = os.path.basename(redact_secrets(p)) or p or "file"
        return "edit", f"✏️ 编辑 `{fn}`", fn
    if name in _WRITE_TOOLS:
        p = str(args.get("Path") or args.get("TargetFile") or args.get("path") or "").strip()
        fn = os.path.basename(redact_secrets(p)) or p or "file"
        return "write", f"📝 写入 `{fn}`", fn
    if name in _READ_TOOLS:
        p = str(args.get("Path") or args.get("AbsolutePath") or args.get("path") or "").strip()
        fn = os.path.basename(redact_secrets(p)) or p or "file"
        return "read", fn, fn
    if name in _CMD_TOOLS:
        summary = redact_secrets(str(args.get("toolSummary") or "").strip())
        cmd = redact_secrets(str(args.get("CommandLine") or args.get("command") or "").strip())
        cmd_one = " ".join(cmd.splitlines())
        shown = summary or _clip(cmd_one, 48) or name
        return "cmd", f"⚡ `{_clip(shown, 48)}`", _clip(cmd_one, 64)
    if name in _SEARCH_TOOLS:
        q = redact_secrets(str(args.get("query") or args.get("Query") or args.get("Pattern") or "").strip())
        return "search", f"🔎 检索 `{_clip(q, 36)}`" if q else f"🔎 `{name}`", ""
    if name in _SUBAGENT_TOOLS:
        role = redact_secrets(str(args.get("Role") or args.get("TypeName") or args.get("name") or "").strip())
        return "subagent", f"🤖 协同 `{_clip(role, 32)}`" if role else f"🤖 `{name}`", ""
    if name == "ask_question":
        q_args = args.get("questions")
        q_txt = ""
        if isinstance(q_args, list) and q_args and isinstance(q_args[0], dict):
            q_txt = redact_secrets(str(q_args[0].get("question") or "").strip())
        return "question", f"❓ 待确认: {_clip(q_txt, 46)}" if q_txt else "❓ 等待用户选择", ""
    if name == "update_steps":
        return "plan", "🧭 更新执行清单", ""
    return "other", f"🔧 `{name}`", ""


def _build_turn_steps(
    events_for_turn: List[Tuple[int, Dict[str, Any]]],
    full_overrides: Dict[int, Dict[str, Any]],
) -> Dict[str, Any]:
    """Assemble readable step trace, final assistant reply, thinking highlight & artifacts."""
    steps: List[Dict[str, str]] = []
    edited_files: List[str] = []
    seen_edits: set = set()
    commands: List[str] = []
    seen_cmds: set = set()
    read_batch: List[str] = []
    seen_reads: set = set()

    last_non_tool_content = ""
    last_any_content = ""
    last_thinking = ""
    last_planner_status = ""
    last_is_error = False
    has_running = False
    error_msgs: List[str] = []
    tool_count = 0

    def _flush_reads() -> None:
        if not read_batch:
            return
        unique_reads = list(dict.fromkeys(read_batch))
        sample = ", ".join(f"`{fn}`" for fn in unique_reads[:3])
        extra = f" 等{len(unique_reads)}个" if len(unique_reads) > 3 else ""
        steps.append({"kind": "tool", "text": f"📖 读取 {sample}{extra}"})
        read_batch.clear()

    def _downgrade_recovered_errors() -> None:
        if not error_msgs and not any(s.get("kind") == "error" for s in steps):
            return
        error_msgs.clear()
        for s in steps:
            if s.get("kind") == "error":
                raw_err = str(s.get("raw_err") or s.get("text") or "")
                s["kind"] = "warn"
                if _TRANSIENT_RETRY_RE.search(raw_err):
                    s["text"] = "⚠️ 网络/限流曾触发重试（已恢复）"
                else:
                    s["text"] = "⚠️ 曾遇异常（已自动恢复）"

    for line_idx, raw_ev in events_for_turn:
        ev = full_overrides.get(line_idx, raw_ev)
        etype = str(ev.get("type") or "")
        st = str(ev.get("status") or "").upper()
        if st == "RUNNING":
            has_running = True

        if etype == "PLANNER_RESPONSE":
            last_planner_status = st or "DONE"
            last_is_error = st == "ERROR"
            tcs = ev.get("tool_calls") or []
            if not isinstance(tcs, list):
                tcs = []

            th = str(ev.get("thinking") or "").strip()
            if th:
                clean_th = redact_secrets(" ".join(ln.strip() for ln in th.splitlines() if ln.strip()))
                if clean_th:
                    last_thinking = clean_th
                    if tcs:
                        # Extract first bold heading or sentence as ultra-short mobile clue
                        first_seg = th.splitlines()[0].strip().strip("*").strip()
                        short_th = _clip(redact_secrets(first_seg or clean_th), 56)
                        if short_th:
                            steps.append({"kind": "thought", "text": f"💭 {short_th}"})

            content_txt = str(ev.get("content") or "").strip()
            err_val = str(ev.get("error") or "").strip()
            if st != "ERROR" and not err_val and (tcs or content_txt or st == "DONE"):
                _downgrade_recovered_errors()

            if content_txt:
                last_any_content = content_txt
                if not tcs:
                    last_non_tool_content = content_txt
                else:
                    _flush_reads()
                    steps.append(
                        {
                            "kind": "message",
                            "text": f"💬 {_clip(beautify_mobile_markdown(redact_secrets(' '.join(content_txt.splitlines()))), 80)}",
                        }
                    )

            for tc in tcs:
                if not isinstance(tc, dict) or not tc.get("name"):
                    continue
                tool_count += 1
                cat, lbl, art = _describe_tool_call(tc)
                if cat == "read":
                    if art and art not in seen_reads:
                        seen_reads.add(art)
                    read_batch.append(lbl)
                    continue
                _flush_reads()
                if cat in ("edit", "write") and art and art not in seen_edits:
                    seen_edits.add(art)
                    edited_files.append(art)
                if cat == "cmd" and art and art not in seen_cmds:
                    seen_cmds.add(art)
                    commands.append(art)
                if not (cat == "plan" and len(steps) > 0 and steps[-1]["text"] == lbl):
                    steps.append({"kind": "tool", "text": lbl})

            if err_val:
                error_msgs.append(err_val)
                last_is_error = True
                _flush_reads()
                steps.append({"kind": "error", "text": f"❌ {_clip(redact_secrets(err_val), 80)}", "raw_err": err_val})

        elif etype == "ERROR_MESSAGE" or st == "ERROR" or ev.get("error"):
            err_txt = str(ev.get("error") or ev.get("content") or "").strip()
            if err_txt:
                error_msgs.append(err_txt)
                _flush_reads()
                steps.append({"kind": "error", "text": f"❌ {_clip(redact_secrets(err_txt), 80)}", "raw_err": err_txt})
            if etype == "ERROR_MESSAGE" or st == "ERROR":
                last_is_error = True

    _flush_reads()

    # Collapse consecutive identical warning/retry rows & strip internal raw_err
    compact_steps: List[Dict[str, str]] = []
    for s in steps:
        clean_s = {"kind": str(s.get("kind") or "tool"), "text": str(s.get("text") or "")}
        if compact_steps and clean_s["kind"] == "warn" and compact_steps[-1]["kind"] == "warn" and compact_steps[-1]["text"] == clean_s["text"]:
            continue
        compact_steps.append(clean_s)
    steps = compact_steps

    # Keep step trace compact & mobile-friendly (head + tail if very long)
    if len(steps) > 10:
        omitted = len(steps) - 9
        steps = steps[:4] + [{"kind": "tool", "text": f"… 略去中间 {omitted} 步执行详情 …"}] + steps[-5:]

    raw_reply = last_non_tool_content or last_any_content
    assistant_reply = clean_markdown_for_mobile(raw_reply, limit=1450, code_limit=520)
    thinking_preview = beautify_mobile_markdown(_clip(last_thinking, 260)) if last_thinking else ""
    error_text = _clip(redact_secrets(error_msgs[-1]), 200) if error_msgs else ""

    return {
        "steps": steps,
        "assistant_reply": assistant_reply,
        "thinking_preview": thinking_preview,
        "error_text": error_text,
        "edited_files": edited_files[:12],
        "commands": commands[:8],
        "tool_count": tool_count,
        "last_planner_status": last_planner_status,
        "last_is_error": last_is_error,
        "has_running": has_running,
        "has_final_reply": bool(last_non_tool_content),
    }


def load_conversation_view(
    conversation_id: str,
    *,
    is_session_running: bool = False,
    target_turn: Optional[int] = None,
    page_start: Optional[int] = None,
    page_size: int = 5,
    cli_dir: str = _DEFAULT_CLI_DIR,
    desktop_dir: str = _DEFAULT_DESKTOP_DIR,
) -> Optional[Dict[str, Any]]:
    """Parse transcript into turns and hydrate full text ONLY for the selected turn."""
    tp_path, full_path = resolve_transcript_paths(
        conversation_id,
        cli_dir=cli_dir,
        desktop_dir=desktop_dir,
    )
    if not tp_path:
        return None

    try:
        st = os.stat(tp_path)
        fallback_mtime = int(st.st_mtime)
    except OSError:
        return None

    indexed_events: List[Tuple[int, Dict[str, Any]]] = []
    try:
        with open(tp_path, "rb") as f:
            for idx, raw_ln in enumerate(f):
                s = raw_ln.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    indexed_events.append((idx, obj))
    except OSError:
        return None

    if not indexed_events:
        return {
            "conversation_id": conversation_id,
            "turn_count": 0,
            "turns": [],
            "selected_turn": None,
            "window_turns": [],
            "window_start": 0,
            "window_end": 0,
            "page_size": page_size,
        }

    # Segment into turns by USER_INPUT
    raw_turns: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_model = ""

    def _new_raw_turn(line_idx: int, step_idx: int, ep: int, content: str, truncated: bool) -> Dict[str, Any]:
        prompt, label = clean_user_prompt_text(content, limit=700)
        return {
            "user_line_idx": line_idx if line_idx >= 0 else None,
            "user_truncated": truncated,
            "user_prompt": prompt or "(未记录用户输入)",
            "mini_label": label or "(未命名轮次)",
            "start_step": step_idx,
            "end_step": step_idx,
            "started_at": ep,
            "ended_at": ep,
            "model": cur_model,
            "events": [],  # List[Tuple[int, Dict[str, Any]]]
            "tool_count": 0,
            "has_final_reply": False,
            "last_planner_status": "",
            "last_is_error": False,
            "has_running": False,
        }

    for line_idx, ev in indexed_events:
        etype = str(ev.get("type") or "")
        st_raw = str(ev.get("status") or "").upper()
        step_idx = int(ev.get("step_index") or 0)
        ep = _parse_iso_epoch(str(ev.get("created_at") or "")) or fallback_mtime
        trunc_fields = ev.get("truncated_fields") or []
        is_trunc = bool(isinstance(trunc_fields, list) and "content" in trunc_fields)

        if etype == "USER_INPUT":
            raw_c = str(ev.get("content") or "")
            _, nxt_lbl = clean_user_prompt_text(raw_c, limit=200)
            # Coalesce empty duplicate back-to-back identical prompts
            if (
                cur is not None
                and not cur["events"]
                and nxt_lbl
                and nxt_lbl == cur["mini_label"]
            ):
                cur["start_step"] = step_idx
                cur["started_at"] = cur["started_at"] or ep
                cur["ended_at"] = max(cur["ended_at"], ep)
                if line_idx >= 0:
                    cur["user_line_idx"] = line_idx
                    cur["user_truncated"] = is_trunc
                continue
            if cur is not None:
                raw_turns.append(cur)
            cur = _new_raw_turn(line_idx, step_idx, ep, raw_c, is_trunc)
            continue

        if cur is None:
            cur = _new_raw_turn(-1, step_idx, ep, "[系统/子代理任务启动]", False)

        cur["end_step"] = max(cur["end_step"], step_idx)
        cur["ended_at"] = max(cur["ended_at"], ep)
        if not cur["started_at"]:
            cur["started_at"] = ep
        if ev.get("model"):
            cur_model = str(ev.get("model") or "").strip()
            cur["model"] = cur_model
        if st_raw == "RUNNING":
            cur["has_running"] = True
        if etype == "PLANNER_RESPONSE":
            cur["last_planner_status"] = st_raw or "DONE"
            cur["last_is_error"] = st_raw == "ERROR"
            tcs = ev.get("tool_calls") or []
            if isinstance(tcs, list):
                cur["tool_count"] += sum(1 for t in tcs if isinstance(t, dict) and t.get("name"))
            if str(ev.get("content") or "").strip() and not tcs:
                cur["has_final_reply"] = True
        elif etype == "ERROR_MESSAGE" or st_raw == "ERROR":
            cur["last_is_error"] = True
        cur["events"].append((line_idx, ev))

    if cur is not None:
        raw_turns.append(cur)

    total_n = len(raw_turns)
    eff_turn = total_n if target_turn is None else max(1, min(total_n, int(target_turn)))

    # Select Mini-Map window
    ps = max(3, min(6, int(page_size)))
    if page_start is not None:
        win_start = max(0, min(max(0, total_n - ps), int(page_start)))
    else:
        sel_idx = eff_turn - 1
        win_start = max(0, min(max(0, total_n - ps), sel_idx - ps + 2))
        if eff_turn == total_n:
            win_start = max(0, total_n - ps)
    win_end = min(total_n, win_start + ps)

    # Hydrate ONLY the selected turn from transcript_full.jsonl if any lines were truncated
    sel_raw = raw_turns[eff_turn - 1]
    wanted_full: set = set()
    if full_path:
        if sel_raw["user_truncated"] and sel_raw["user_line_idx"] is not None:
            wanted_full.add(sel_raw["user_line_idx"])
        # Hydrate the final assistant output + last few events of selected turn if truncated
        for lidx, ev in sel_raw["events"]:
            tf = ev.get("truncated_fields") or []
            if isinstance(tf, list) and tf:
                wanted_full.add(lidx)

    full_overrides = _read_full_lines(full_path, wanted_full) if wanted_full else {}
    if sel_raw["user_line_idx"] is not None and sel_raw["user_line_idx"] in full_overrides:
        u_ev = full_overrides[sel_raw["user_line_idx"]]
        p_full, l_full = clean_user_prompt_text(str(u_ev.get("content") or ""), limit=700)
        if p_full:
            sel_raw["user_prompt"] = p_full
        if l_full:
            sel_raw["mini_label"] = l_full

    now_sec = int(datetime.now().timestamp())

    def _turn_status(idx1: int, rt: Dict[str, Any]) -> str:
        is_last = idx1 == total_n
        if rt["last_is_error"] or rt["last_planner_status"] == "CANCELED":
            return "error"
        if is_last and (
            is_session_running
            or (rt["has_running"] and not rt["has_final_reply"] and (now_sec - (rt["ended_at"] or now_sec)) <= 180)
            or (not rt["has_final_reply"] and (now_sec - (rt["ended_at"] or 0)) <= 45)
        ):
            return "running"
        return "done"

    turn_summaries: List[Dict[str, Any]] = []
    for idx1, rt in enumerate(raw_turns, start=1):
        turn_summaries.append(
            {
                "turn_no": idx1,
                "time_label": _fmt_hhmm(rt["started_at"] or rt["ended_at"]),
                "mini_label": rt["mini_label"],
                "status": _turn_status(idx1, rt),
                "tool_count": int(rt["tool_count"]),
                "start_step": rt["start_step"],
                "end_step": rt["end_step"],
            }
        )

    sel_built = _build_turn_steps(sel_raw["events"], full_overrides)
    sel_status = _turn_status(eff_turn, sel_raw)
    sel_latest_step = ""
    for item in reversed(sel_built["steps"]):
        t = str(item.get("text") or "").strip()
        if t and not t.startswith("…"):
            sel_latest_step = t
            break
    sel_outcome_raw = sel_built["assistant_reply"] or sel_built["thinking_preview"]
    sel_intent = sel_raw["user_prompt"] or sel_raw["mini_label"]
    if _is_trivial_ack_prompt(sel_intent) and turn_summaries:
        prev_sub = _find_prior_substantive_label(turn_summaries, eff_turn)
        if prev_sub:
            sel_intent = f"{prev_sub}（确认：{sel_intent}）"
    sel_brief = _synthesize_brief_summary(
        is_running=(sel_status == "running"),
        is_waiting=False,
        intent=sel_intent,
        latest_step=sel_latest_step,
        edited_files=sel_built["edited_files"],
        tool_count=sel_built["tool_count"],
        outcome_clean=clip_markdown_preserving_fences(sel_outcome_raw, 200, suffix="…") if sel_outcome_raw else "",
        thinking_preview=_clip(sel_built["thinking_preview"], 150),
        error_text=_clip(sel_built["error_text"], 120),
    )
    selected_turn = {
        "turn_no": eff_turn,
        "time_label": _fmt_hhmm(sel_raw["started_at"] or sel_raw["ended_at"]),
        "started_at": sel_raw["started_at"],
        "ended_at": sel_raw["ended_at"],
        "model": sel_raw["model"],
        "status": sel_status,
        "user_prompt": sel_raw["user_prompt"],
        "mini_label": sel_raw["mini_label"],
        "brief_summary": sel_brief,
        "steps": sel_built["steps"],
        "assistant_reply": sel_built["assistant_reply"],
        "thinking_preview": sel_built["thinking_preview"],
        "error_text": sel_built["error_text"],
        "edited_files": sel_built["edited_files"],
        "commands": sel_built["commands"],
        "tool_count": sel_built["tool_count"],
    }

    return {
        "conversation_id": conversation_id,
        "turn_count": total_n,
        "turns": turn_summaries,
        "selected_turn": selected_turn,
        "window_turns": turn_summaries[win_start:win_end],
        "window_start": win_start,
        "window_end": win_end,
        "page_size": ps,
    }


def get_latest_turn_brief(
    conversation_id: str,
    *,
    is_session_running: bool = False,
    cli_dir: str = _DEFAULT_CLI_DIR,
    desktop_dir: str = _DEFAULT_DESKTOP_DIR,
) -> Dict[str, Any]:
    """Lightweight helper returning latest turn prompt & summary snippet for alert cards."""
    view = load_conversation_view(
        conversation_id,
        is_session_running=is_session_running,
        page_size=3,
        cli_dir=cli_dir,
        desktop_dir=desktop_dir,
    )
    if not view or not view.get("selected_turn"):
        return {}
    st = view["selected_turn"]
    return {
        "turn_count": view["turn_count"],
        "turn_no": st["turn_no"],
        "user_prompt": _clip(st["user_prompt"], 160),
        "mini_label": st["mini_label"],
        "thinking_preview": _clip(st["thinking_preview"], 120),
    }


def _find_prior_substantive_label(turns: List[Dict[str, Any]], before_turn_no: int) -> str:
    for item in reversed(turns):
        tno = int(item.get("turn_no") or 0)
        if tno >= before_turn_no:
            continue
        lbl = str(item.get("mini_label") or "").strip()
        if not lbl or _is_trivial_cli_prompt(lbl) or _is_trivial_ack_prompt(lbl):
            continue
        return lbl
    return ""


def _synthesize_brief_summary(
    *,
    is_running: bool,
    is_waiting: bool,
    intent: str,
    latest_step: str,
    edited_files: List[str],
    tool_count: int,
    outcome_clean: str,
    thinking_preview: str,
    error_text: str,
) -> str:
    """Assemble a concise 0-token local summary suitable for Progress Briefing & Turn Detail."""
    parts: List[str] = []
    if is_waiting:
        lead = f"⏸️ 正在等待人工审批（{latest_step}）" if latest_step else "⏸️ 正在等待人工审批，点击下方批准或拒绝后继续。"
        parts.append(lead)
    elif is_running:
        if outcome_clean:
            parts.append(f"🔄 进行中：{outcome_clean}")
        elif thinking_preview:
            parts.append(f"🔄 进行中：{thinking_preview}")
        elif latest_step:
            parts.append(f"🔄 正在执行：{latest_step}")
        else:
            parts.append(f"🔄 正在处理「{_clip(intent, 56)}」" if intent else "🔄 任务执行中…")
    else:
        if outcome_clean:
            parts.append(f"✅ 结果：{outcome_clean}")
        elif error_text:
            parts.append(f"❌ 异常：{error_text}")
        elif latest_step:
            parts.append(f"📌 最近动作：{latest_step}")
        else:
            parts.append("⏸️ 暂无新输出")

    meta_bits: List[str] = []
    if edited_files:
        files_txt = ", ".join(f"`{fn}`" for fn in edited_files[:3])
        if len(edited_files) > 3:
            files_txt += f" 等{len(edited_files)}文件"
        meta_bits.append(f"改动 {files_txt}")
    if tool_count > 0:
        meta_bits.append(f"调用工具 {tool_count} 次")
    if meta_bits:
        parts.append("🛠️ " + " · ".join(meta_bits))
    return "\n".join(parts)


def extract_agent_progress_snapshot(
    conversation_id: str,
    *,
    is_running: bool = False,
    is_waiting: bool = False,
    reply_limit: int = 1550,
    cli_dir: str = _DEFAULT_CLI_DIR,
    desktop_dir: str = _DEFAULT_DESKTOP_DIR,
) -> Dict[str, Any]:
    """Build a compact structured snapshot for Status Briefings, Focus Live Stream & Away Rollups."""
    view = load_conversation_view(
        conversation_id,
        is_session_running=bool(is_running or is_waiting),
        page_size=5,
        cli_dir=cli_dir,
        desktop_dir=desktop_dir,
    )
    if not view or not view.get("selected_turn"):
        return {}
    all_turns = list(view.get("turns") or [])
    total_n = int(view.get("turn_count") or 0)
    st = view["selected_turn"]
    skipped_cli_cmd = ""

    # If the very latest turn is an empty CLI utility command (e.g. `exit`, `/hooks`),
    # inspect the most recent substantive turn so Progress Briefing shows real work.
    if not is_running and not is_waiting:
        latest_prompt = str(st.get("user_prompt") or st.get("mini_label") or "").strip()
        if (
            _is_trivial_cli_prompt(latest_prompt)
            and not str(st.get("assistant_reply") or "").strip()
            and not str(st.get("thinking_preview") or "").strip()
            and not st.get("steps")
            and int(st.get("tool_count") or 0) == 0
            and len(all_turns) > 1
        ):
            fallback_tno = None
            for item in reversed(all_turns[:-1]):
                lbl = str(item.get("mini_label") or "").strip()
                if not _is_trivial_cli_prompt(lbl) or int(item.get("tool_count") or 0) > 0:
                    fallback_tno = int(item.get("turn_no") or 0)
                    break
            if fallback_tno and fallback_tno != int(st.get("turn_no") or 0):
                sub_view = load_conversation_view(
                    conversation_id,
                    is_session_running=False,
                    target_turn=fallback_tno,
                    page_size=5,
                    cli_dir=cli_dir,
                    desktop_dir=desktop_dir,
                )
                if sub_view and sub_view.get("selected_turn"):
                    skipped_cli_cmd = latest_prompt
                    st = sub_view["selected_turn"]

    steps = list(st.get("steps") or [])
    latest_step = ""
    for item in reversed(steps):
        t = str(item.get("text") or "").strip()
        if t and not t.startswith("…"):
            latest_step = t
            break

    raw_prompt = str(st.get("user_prompt") or "").strip()
    raw_label = str(st.get("mini_label") or "").strip()
    base_intent = raw_prompt or raw_label
    cur_tno = int(st.get("turn_no") or 0)
    if _is_trivial_ack_prompt(base_intent) and all_turns:
        prev_sub = _find_prior_substantive_label(all_turns, cur_tno)
        if prev_sub:
            base_intent = f"{prev_sub}（确认：{base_intent}）"
    if skipped_cli_cmd and base_intent:
        base_intent = f"{base_intent} · 末轮CLI:`{skipped_cli_cmd}`"

    reply_raw = str(st.get("assistant_reply") or "").strip()
    outcome_raw = reply_raw or str(st.get("thinking_preview") or "").strip()
    outcome_clean = clip_markdown_preserving_fences(outcome_raw, 280, suffix="…") if outcome_raw else ""
    reply_clipped = clip_markdown_preserving_fences(reply_raw, reply_limit) if reply_raw else ""
    edited_files = list(st.get("edited_files") or [])
    tool_count = int(st.get("tool_count") or 0)
    thinking_preview = _clip(str(st.get("thinking_preview") or ""), 240)
    error_text = str(st.get("error_text") or "")

    brief_summary = _synthesize_brief_summary(
        is_running=is_running,
        is_waiting=is_waiting,
        intent=base_intent,
        latest_step=latest_step,
        edited_files=edited_files,
        tool_count=tool_count,
        outcome_clean=clip_markdown_preserving_fences(outcome_raw, 180, suffix="…") if outcome_raw else "",
        thinking_preview=_clip(thinking_preview, 140),
        error_text=_clip(error_text, 120),
    )

    return {
        "has_transcript": True,
        "conversation_id": view.get("conversation_id") or conversation_id,
        "turn_count": total_n,
        "turn_no": cur_tno,
        "turn_status": str(st.get("status") or "done"),
        "time_label": str(st.get("time_label") or "--:--"),
        "intent": _clip(base_intent, 130),
        "user_prompt": raw_prompt,
        "mini_label": raw_label,
        "steps": steps,
        "latest_step": _clip(latest_step, 110),
        "edited_files": edited_files,
        "commands": list(st.get("commands") or []),
        "tool_count": tool_count,
        "reply_full": reply_clipped,
        "outcome": outcome_clean,
        "brief_summary": brief_summary,
        "thinking_preview": thinking_preview,
        "error_text": error_text,
    }
