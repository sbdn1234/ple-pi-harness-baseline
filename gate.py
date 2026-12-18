"""提出前決定論ゲート。

モデル呼び出しなしに、作業ディレクトリの成果物を機械的に検査する。
目的は内容の良し悪しの判定ではなく、「成果物が無い・空・壊れている・
プレースホルダが残っている」といった、採点以前に失点する事故の止血である。
呼び出し側は、ゲート不合格でも回数上限や残り時間で必ず提出へ進む
（fail-open）こと。ゲート自体の不具合で成果物を捨ててはならない。
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 以前
    tomllib = None

SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".tox",
}
TRANSIENT_SUFFIXES = (".pyc", ".pyo", ".tmp", ".swp", "~")
TRANSIENT_NAMES = {".DS_Store", "Thumbs.db"}
MAX_FILES = 4000
MAX_TEXT_BYTES = 2_000_000
MAX_PROBLEMS = 20
TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".yaml", ".yml",
    ".toml", ".py", ".js", ".ts", ".html", ".xml", ".svg", ".tex",
    ".rst", ".ini", ".cfg", ".sh",
}
DELIVERABLE_EXTS = TEXT_EXTS | {
    ".pdf", ".docx", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".gif",
    ".step", ".stp", ".stl", ".iges", ".igs", ".dxf", ".zip",
}
PLACEHOLDER_RE = re.compile(
    r"\b(?:TODO|TBD|FIXME|XXX)\b|lorem\s+ipsum|<\s*insert\b|"
    r"\[\s*insert\b|placeholder\s+(?:text|value|content)",
    re.IGNORECASE,
)
OUTPUT_KEYWORD_RE = re.compile(
    r"\b(?:save|write|create|produce|generate|export|output|deliver|"
    r"submit|named?|called)\b",
    re.IGNORECASE,
)
FILENAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]*\.[A-Za-z0-9]{1,10}")
NONFINITE_CELLS = {
    "nan", "+nan", "-nan", "inf", "+inf", "-inf",
    "infinity", "+infinity", "-infinity",
}


@dataclass
class GateResult:
    ok: bool
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)


def snapshot(workdir: str | Path) -> dict[str, tuple[int, int]]:
    """作業ディレクトリの {相対パス: (サイズ, mtime_ns)} を取る。"""
    root = Path(workdir)
    result: dict[str, tuple[int, int]] = {}
    if not root.is_dir():
        return result
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".git")
        )
        for name in sorted(filenames):
            if len(result) >= MAX_FILES:
                return result
            path = Path(dirpath) / name
            try:
                if path.is_symlink():
                    continue
                st = path.stat()
            except OSError:
                continue
            result[path.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns)
    return result


def _is_transient(rel: str) -> bool:
    name = Path(rel).name
    return (
        name in TRANSIENT_NAMES
        or name.endswith(TRANSIENT_SUFFIXES)
        or "__pycache__" in Path(rel).parts
    )


def changed_files(workdir: str | Path, before: dict) -> list[str]:
    after = snapshot(workdir)
    return sorted(
        rel for rel, meta in after.items()
        if before.get(rel) != meta and not _is_transient(rel)
    )


def expected_files(prompt: str) -> list[str]:
    """課題文で「保存/作成せよ」と言及されたファイル名を抽出する。

    入力ファイルへの言及を誤検出しないよう、出力系キーワードを
    含む文の中のファイル名だけを対象にする。
    """
    found: list[str] = []
    if not prompt:
        return found
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", prompt):
        if not OUTPUT_KEYWORD_RE.search(sentence):
            continue
        for cand in FILENAME_RE.findall(sentence):
            cand = cand.strip("`'\"()[]{}<>,;:")
            if "://" in cand or cand.startswith(("http.", "www.")):
                continue
            if Path(cand).suffix.lower() not in DELIVERABLE_EXTS:
                continue
            if len(Path(cand).stem) < 2:
                continue
            if cand not in found:
                found.append(cand)
    return found[:20]


def _check_table(rel: str, text: str, delimiter: str, problems: list[str]) -> None:
    try:
        csv.field_size_limit(10_000_000)
        rows = [
            row for row in csv.reader(io.StringIO(text), delimiter=delimiter)
            if any(cell.strip() for cell in row)
        ]
    except csv.Error as exc:
        problems.append(f"{rel} could not be parsed as a table: {exc}")
        return
    if not rows:
        problems.append(f"{rel} contains no data rows.")
        return
    width = len(rows[0])
    ragged = sum(1 for row in rows[1:] if len(row) != width)
    if ragged:
        problems.append(
            f"{rel} has {ragged} row(s) whose column count differs "
            f"from the first row ({width})."
        )
    nonfinite = sum(
        1 for row in rows for cell in row
        if cell.strip().lower() in NONFINITE_CELLS
    )
    if nonfinite:
        problems.append(
            f"{rel} contains {nonfinite} non-finite value(s) (NaN/Infinity)."
        )


def _check_text(rel: str, text: str, problems: list[str]) -> None:
    ext = Path(rel).suffix.lower()
    match = PLACEHOLDER_RE.search(text)
    if match:
        line = text.count("\n", 0, match.start()) + 1
        problems.append(
            f"{rel}:{line} still contains a placeholder marker ({match.group(0)!r})."
        )
    if ext == ".json":
        def _reject(value: str) -> None:
            raise ValueError(f"non-finite constant {value}")

        try:
            json.loads(text, parse_constant=_reject)
        except Exception as exc:  # JSONDecodeError / ValueError
            problems.append(f"{rel} is not valid JSON: {exc}")
    elif ext == ".py":
        try:
            compile(text, rel, "exec")
        except SyntaxError as exc:
            problems.append(
                f"{rel}:{exc.lineno or '?'} does not parse as Python: {exc.msg}"
            )
    elif ext == ".toml" and tomllib is not None:
        try:
            tomllib.loads(text)
        except Exception as exc:
            problems.append(f"{rel} is not valid TOML: {exc}")
    elif ext in {".yaml", ".yml"}:
        for i, line in enumerate(text.splitlines(), 1):
            if line.startswith("\t") or re.match(r"^ +\t", line):
                problems.append(f"{rel}:{i} uses tab indentation, which YAML forbids.")
                break
    elif ext in {".csv", ".tsv"}:
        _check_table(rel, text, "\t" if ext == ".tsv" else ",", problems)
    if ext in {".md", ".markdown"}:
        fences = sum(
            1 for line in text.splitlines()
            if line.lstrip().startswith(("```", "~~~"))
        )
        if fences % 2:
            problems.append(f"{rel} has an unclosed Markdown code fence.")


def check_gate(workdir: str | Path, before: dict, prompt: str = "") -> GateResult:
    """成果物を検査する。例外は投げず、問題を problems に集める。"""
    root = Path(workdir)
    after = snapshot(root)
    changed = sorted(
        rel for rel, meta in after.items()
        if before.get(rel) != meta and not _is_transient(rel)
    )
    problems: list[str] = []
    warnings: list[str] = []
    if not changed:
        problems.append(
            "No file in the working directory was created or modified. "
            "Write the deliverable file(s) the task asks for before finishing."
        )
    for rel in changed[:200]:
        path = root / rel
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size == 0:
            if Path(rel).name != ".gitkeep":
                problems.append(f"{rel} is empty (0 bytes).")
            continue
        if Path(rel).suffix.lower() in TEXT_EXTS:
            if size > MAX_TEXT_BYTES:
                warnings.append(f"{rel} is too large for the gate to inspect.")
                continue
            try:
                text = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                problems.append(f"{rel} is not readable UTF-8 text: {exc}")
                continue
            _check_text(rel, text, problems)
    existing_basenames = {Path(rel).name for rel in after}
    for expected in expected_files(prompt):
        if expected in after or Path(expected).name in existing_basenames:
            continue
        problems.append(
            f"The task asks for '{expected}', but no such file exists "
            "in the working directory."
        )
    problems = list(dict.fromkeys(problems))[:MAX_PROBLEMS]
    return GateResult(
        ok=not problems, problems=problems, warnings=warnings, changed=changed
    )


def feedback_prompt(result: GateResult, round_no: int, max_rounds: int) -> str:
    lines = [
        f"[Harness pre-submission gate {round_no}/{max_rounds}] "
        "Deterministic checks on your deliverable files failed:",
        "",
    ]
    lines += [f"- {problem}" for problem in result.problems]
    lines += [
        "",
        "Fix only these problems, re-read the task requirements, and verify "
        "the files on disk (re-open them / re-run your checks) before "
        "finishing. If a flagged item is genuinely required by the task "
        "(for example the deliverable must literally contain that marker), "
        "leave it unchanged and finish: the harness submits once the gate "
        "rounds are exhausted rather than discarding your work.",
    ]
    return "\n".join(lines)


# --- タスクコンテナ側の成果物を検査するための入口 -------------------------
# 成果物はハーネス側ではなくタスクコンテナにあるため、呼び出し側が
# session.exec(SNAPSHOT_COMMAND) で一覧を取り、変更されたテキスト
# ファイルの中身を session.read_file で取得してここへ渡す。
SNAPSHOT_COMMAND = (
    "find . \\( -name .git -o -name node_modules -o -name __pycache__ "
    "-o -name .venv -o -name venv \\) -prune -o -type f "
    "-printf '%s\\t%T@\\t%p\\n' 2>/dev/null | head -n 4000"
)


def parse_snapshot_output(text: str) -> dict[str, tuple[int, str]]:
    """SNAPSHOT_COMMAND の出力（サイズ<TAB>mtime<TAB>パス）を辞書化する。"""
    result: dict[str, tuple[int, str]] = {}
    for line in (text or "").splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        try:
            size = int(parts[0])
        except ValueError:
            continue
        rel = parts[2][2:] if parts[2].startswith("./") else parts[2]
        if rel:
            result[rel] = (size, parts[1])
    return result


def changed_from(before: dict, after: dict) -> list[str]:
    return sorted(
        rel for rel, meta in after.items()
        if before.get(rel) != meta and not _is_transient(rel)
    )


def check_deliverables(
    before: dict,
    after: dict,
    contents: dict[str, bytes | None],
    prompt: str = "",
) -> GateResult:
    """スナップショット差分と取得済み中身から成果物を検査する。

    contents に無い／None のテキストファイルは「検査できなかった」
    警告に留め、不合格にはしない（fail-open）。
    """
    changed = changed_from(before, after)
    problems: list[str] = []
    warnings: list[str] = []
    if not changed:
        problems.append(
            "No file in the working directory was created or modified. "
            "Write the deliverable file(s) the task asks for before finishing."
        )
    for rel in changed[:200]:
        size = after[rel][0]
        if size == 0:
            if Path(rel).name != ".gitkeep":
                problems.append(f"{rel} is empty (0 bytes).")
            continue
        if Path(rel).suffix.lower() in TEXT_EXTS:
            data = contents.get(rel)
            if data is None:
                warnings.append(f"{rel} could not be fetched for gate inspection.")
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                problems.append(f"{rel} is not readable UTF-8 text: {exc}")
                continue
            _check_text(rel, text, problems)
    existing_basenames = {Path(rel).name for rel in after}
    for expected in expected_files(prompt):
        if expected in after or Path(expected).name in existing_basenames:
            continue
        problems.append(
            f"The task asks for '{expected}', but no such file exists "
            "in the working directory."
        )
    problems = list(dict.fromkeys(problems))[:MAX_PROBLEMS]
    return GateResult(
        ok=not problems, problems=problems, warnings=warnings, changed=changed
    )
