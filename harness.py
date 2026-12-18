# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pi coding agent harness (`@earendil-works/pi-coding-agent`).

Runs headless Pi sessions for a task. Pi runs in the serve container while the
task's files live in the task container. `task-tools.ts` replaces Pi's built-in
`read`, `write`, `edit`, and `bash` tools with versions that operate on the task
container through `taskbridge.Relay`, and the task's MCP servers are proxied
through the same relay. Pi's agent loop handles model calls, tool execution,
retries, and conversation compaction, returning its last response as the final
message.

止血（fail-safe）層として、ベースラインに次を追加している:

* 提出前決定論ゲート (`gate.py`): セッション終了ごとに成果物を機械検査し
  （有無・空・プレースホルダ・JSON/Python/CSV 等の破損・課題指定ファイルの
  欠落）、不合格なら具体的な問題一覧を渡して新しい Pi セッションで修正させる。
  回数上限と残り時間で必ず提出へ進む fail-open。
* ウォッチドッグ: 無イベント（ストール）、同一ツール呼び出しの反復、
  ツールエラーの連続を検出してセッションを止め、ファイルを引き継いで再開する。
* チェックポイント・リザーブ: 初回セッションは期限前に余裕を残して止め、
  ゲート確認と修正・仕上げの時間を確保する。
* Pi が無応答で終了した場合も、残り時間があれば再開し、成果物があれば
  最終メッセージが無くても提出する。

The model is configured from the environment variables set by the evaluator in
`models.json` for each task. Claude and Gemini models use their native APIs
under Pi's built-in provider names (`anthropic` and `google`) so Pi's catalog
supplies their limits, thinking support, and image input capabilities. Any other
model uses the OpenAI-compatible `MODEL_BASE_URL` and `MODEL_API_KEY` under a
custom `model` provider with `UNKNOWN_MODEL` limits.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any

import gate
import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
# npm ci, from package-lock.json
PI = shutil.which("pi") or str(HERE / "node_modules" / ".bin" / "pi")
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = "max"
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
CATALOG_TIMEOUT_SEC = 30


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
  try:
    value = int(os.environ.get(name, ""))
  except ValueError:
    return default
  return max(lo, min(hi, value))


# 提出前ゲートの修正ラウンド上限（0 でゲート無効）
GATE_MAX_ROUNDS = _env_int("GATE_MAX_ROUNDS", 2, 0, 5)
# Pi セッション総数の上限（初回＋ゲート修正＋ウォッチドッグ再開）
MAX_PI_RUNS = _env_int("MAX_PI_RUNS", 4, 1, 8)
# ツール実行中でないのにイベントが無い状態をストールとみなす秒数
STALL_SEC = _env_int("WATCHDOG_STALL_SEC", 900, 120, 3600)
# ツール実行が終わらない上限（exec 上限 600 秒＋余裕）
TOOL_STALL_SEC = 780
# これ未満の残り時間では再開せず提出する
MIN_RESUME_SEC = 300
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
NOTE = (
    "You are working on an engineering task. Your tools act on the task's Linux"
    " container, whose working directory is {workdir}; it has no internet"
    " access. Read the whole instruction and the files it points to, put every"
    " deliverable exactly where and in the format the instruction asks, and"
    " check what you wrote. Write a first complete draft of the deliverable"
    " early (within the first third of your time budget) and keep it updated"
    " on disk as you improve it: if this session is interrupted, a fresh"
    " session resumes from the files on disk, not from this conversation."
    " Before finishing, re-read the instruction, re-open every deliverable"
    " file, and verify it is complete and parseable, with no placeholder"
    " markers (TODO/TBD/FIXME) left in it; a deterministic pre-submission"
    " gate checks exactly that and will send you back to fix failures. When"
    " you are done, reply with a short summary of what you delivered and"
    " where."
)


def provider() -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
) -> tuple[str, str]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.

  Returns:
    A tuple of `(provider_name, model_name)`.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider()
  models = agent_dir / "models.json"
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if not in_catalog(name, model, env):
    config["models"] = [{"id": model, "name": model, **UNKNOWN_MODEL}]
    models.write_text(json.dumps({"providers": {name: config}}))
  settings = {
      "defaultProjectTrust": "never",
      "quietStartup": True,
      "cacheWarming": "off",
      "retry": {"maxRetries": 6, "maxAgentDelayMs": 60000},
  }
  (agent_dir / "settings.json").write_text(json.dumps(settings))
  servers = {
      s["name"]: {"url": relay.mcp_url(s["name"]), "timeout": 300}
      for s in session.mcp_servers
  }
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model


class Run:
  """Tracks JSON stream events from a single Pi subprocess run.

  ウォッチドッグ判定に必要な最終イベント時刻・ツール実行状態・
  同一呼び出しの連続回数・ツールエラーの連続回数も保持する。
  """

  def __init__(self, session: taskbridge.Session, model: str):
    self.session, self.model, self.replies = session, model, 0
    self.last_event = time.monotonic()
    self.tool_started_at: float | None = None
    self.last_signature = ""
    self.repeat_streak = 0
    self.consecutive_errors = 0
    self.model_errors = 0

  def watchdog(self) -> str | None:
    """ストール／ループなら停止理由を、正常なら None を返す。"""
    now = time.monotonic()
    if self.tool_started_at is not None:
      if now - self.tool_started_at > TOOL_STALL_SEC:
        return (
            f"a tool execution produced no event for"
            f" {int(now - self.tool_started_at)}s"
        )
    elif now - self.last_event > STALL_SEC:
      return f"no agent event for {int(now - self.last_event)}s (stall)"
    if self.repeat_streak >= 6:
      return "the same tool call was repeated 6 times in a row (loop)"
    if self.consecutive_errors >= 8:
      return "8 consecutive tool errors"
    return None

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    self.last_event = time.monotonic()
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      text = "\n".join(
          b.get("text", "")
          for b in message.get("content") or []
          if b.get("type") == "text"
      )
      if text.strip():
        self.session.final_message = text.strip()
      if message.get("stopReason") == "error":
        self.model_errors += 1
        await self.session.log(
            f"pi: model error: {message.get('errorMessage')}"
        )
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      await self.session.usage(
          self.model,
          input_tokens=u.get("input", 0)
          + u.get("cacheRead", 0)
          + u.get("cacheWrite", 0),
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
    elif kind == "tool_execution_start":
      self.tool_started_at = time.monotonic()
      signature = str(event.get("toolName")) + json.dumps(
          event.get("args"), sort_keys=True, default=str
      )[:2000]
      if signature == self.last_signature:
        self.repeat_streak += 1
      else:
        self.last_signature, self.repeat_streak = signature, 1
      await self.session.log(
          f"pi: {event.get('toolName')} {json.dumps(event.get('args'))[:300]}"
      )
    elif kind == "tool_execution_end":
      self.tool_started_at = None
      result = event.get("result") or {}
      if event.get("isError") or (
          isinstance(result, dict) and result.get("isError")
      ):
        self.consecutive_errors += 1
      else:
        self.consecutive_errors = 0
    elif kind in ("auto_retry_start", "compaction_start"):
      await self.session.log(f"pi: {kind} {json.dumps(event)[:300]}")

  async def on_line(self, line: bytes) -> None:
    """Parses a raw stdout line from Pi as JSON and forwards it to `on_event`.

    Args:
      line: Raw line bytes emitted by Pi.
    """
    try:
      event = json.loads(line)
    except ValueError:
      return
    if isinstance(event, dict):
      await self.on_event(event)


def _join(workdir: str, rel: str) -> str:
  return rel if rel.startswith("/") else workdir.rstrip("/") + "/" + rel


async def _snapshot(session: taskbridge.Session) -> dict:
  """タスクコンテナの作業ディレクトリ一覧を取る。失敗時は空（fail-open）。"""
  try:
    out = await session.exec(gate.SNAPSHOT_COMMAND, timeout_sec=60)
  except Exception:  # ゲートは提出を止めてはならない
    return {}
  if out.get("error"):
    return {}
  return gate.parse_snapshot_output(out.get("output") or "")


async def _probe_expected(
    session: taskbridge.Session, prompt: str, known_basenames: set[str]
) -> tuple[dict, dict]:
  """作業ディレクトリ外に置かれた課題指定ファイルの存在と中身を確認する。"""
  meta: dict = {}
  contents: dict = {}
  for expected in gate.expected_files(prompt):
    if pathlib.PurePosixPath(expected).name in known_basenames:
      continue
    candidates = [expected]
    if "/" in expected and not expected.startswith("/"):
      candidates.append("/" + expected)  # 絶対パスの先頭 / が落ちた場合
    for cand in candidates:
      path = _join(session.workdir, cand)
      try:
        out = await session.exec(
            f"test -f {shlex.quote(path)}", timeout_sec=30
        )
      except Exception:
        continue
      if out.get("exit_code") != 0:
        continue
      data = None
      if pathlib.PurePosixPath(expected).suffix.lower() in gate.TEXT_EXTS:
        try:
          data = await session.read_file(path)
        except Exception:
          data = None
      if data is not None and len(data) <= gate.MAX_TEXT_BYTES:
        meta[expected] = (len(data), hashlib.sha256(data).hexdigest())
        contents[expected] = data
      else:
        meta[expected] = (1, "exists")
        contents[expected] = None
      break
  return meta, contents


async def _run_gate(
    session: taskbridge.Session, before: dict, prompt: str
) -> gate.GateResult | None:
  """成果物を決定論ゲートで検査する。検査不能なら None（fail-open）。"""
  after = await _snapshot(session)
  if not after:
    return None
  known = {pathlib.PurePosixPath(rel).name for rel in after}
  exp_meta, contents = await _probe_expected(session, prompt, known)
  after.update(exp_meta)
  changed = gate.changed_from(before, after)
  for rel in changed[:100]:
    if rel in contents:
      continue
    if pathlib.PurePosixPath(rel).suffix.lower() not in gate.TEXT_EXTS:
      continue
    if after[rel][0] > gate.MAX_TEXT_BYTES:
      contents[rel] = None
      continue
    try:
      contents[rel] = await session.read_file(_join(session.workdir, rel))
    except Exception:
      contents[rel] = None
  return gate.check_deliverables(before, after, contents, prompt)


def _resume_prompt(
    instruction: str, reason: str, result: gate.GateResult | None, left: float
) -> str:
  lines = [
      "[Harness resume] The previous agent session ended before the task was"
      f" verified complete: {reason}.",
      "Your conversation context was reset, but all files in the working"
      " directory persist. First inspect the working directory and the"
      " existing deliverable file(s); do not start over or discard correct"
      " work. If you were repeating a failing approach, change approach.",
      f"About {max(int(left // 60), 0)} minutes remain. Prioritize a"
      " complete, verified deliverable over further exploration.",
  ]
  if result is not None and result.changed:
    lines.append(
        "Files created or modified so far: " + ", ".join(result.changed[:30])
    )
  if result is not None and result.problems:
    lines += ["", "Deterministic pre-submission gate problems to fix:"]
    lines += [f"- {problem}" for problem in result.problems]
  lines += ["", "Original task instruction:", "", instruction]
  return "\n".join(lines)


async def solve(session: taskbridge.Session) -> str:
  """Runs Pi on a single task and returns the final response.

  Creates an isolated temporary agent home, configures tools and MCP servers to
  communicate through `taskbridge.Relay`, and feeds the task instruction on
  standard input. セッション終了ごとに提出前ゲートで成果物を検査し、
  ウォッチドッグ停止・無応答終了・ゲート不合格の場合は、残り時間と
  回数上限の範囲でファイルを引き継いで再開する。

  Args:
    session: Active task session.

  Returns:
    The final message produced by Pi.

  Raises:
    RuntimeError: If Pi exits before the model produces any assistant reply
      and no deliverable file was written.
  """
  before = await _snapshot(session)
  known = {pathlib.PurePosixPath(rel).name for rel in before}
  exp_meta, _ = await _probe_expected(session, session.instruction, known)
  before.update(exp_meta)
  left = session.time_left()
  prompt = session.instruction
  if left:
    prompt = (
        f"[Harness] About {int(left // 60)} minutes are available for this"
        " task. Create a first complete draft of the deliverable early,"
        " then improve it.\n\n" + prompt
    )
  total_replies = 0
  gate_failures = 0
  last_done = None
  last_result: gate.GateResult | None = None
  with tempfile.TemporaryDirectory(
      prefix="pi-",
      dir=os.environ.get("HOME") or None,
      ignore_cleanup_errors=True,
  ) as scratch:
    agent_dir, work = (
        pathlib.Path(scratch) / "agent",
        pathlib.Path(scratch) / "work",
    )
    agent_dir.mkdir()
    work.mkdir()
    async with taskbridge.Relay(session) as relay:
      env = relay.env()
      env.update(
          PI_CODING_AGENT_DIR=str(agent_dir),
          PI_OFFLINE="1",
          PI_SKIP_VERSION_CHECK="1",
          PI_TELEMETRY="0",
          NODE_NO_WARNINGS="1",
          TASK_WORKDIR=session.workdir,
      )
      name, model = await asyncio.to_thread(
          configure, agent_dir, relay, session, env
      )
      argv = [
          PI,
          "--print",
          "--mode",
          "json",
          "--no-session",
          "-nc",
          "-ns",
          "-np",
          "-na",
          "-e",
          str(HERE / "task-tools.ts"),
          "--provider",
          name,
          "--model",
          model,
          "--thinking",
          THINKING,
          "--append-system-prompt",
          NOTE.format(workdir=session.workdir),
      ]
      for attempt in range(1, MAX_PI_RUNS + 1):
        left = session.time_left()
        reserve = STOP_BEFORE_SEC
        if attempt == 1 and GATE_MAX_ROUNDS > 0 and left and left > 1800:
          # 初回は検証・修正の時間を残して止める（チェックポイント）
          reserve = int(max(STOP_BEFORE_SEC, min(1200, left * 0.12)))
        run = Run(session, model)
        done = await taskbridge.run_process(
            argv,
            session,
            env=env,
            cwd=str(work),
            on_line=run.on_line,
            stdin=prompt.encode(),
            stop_before_sec=reserve,
            log_prefix="pi: ",
            watchdog=run.watchdog,
        )
        total_replies += run.replies
        last_done = done
        result = None
        left = session.time_left()
        if GATE_MAX_ROUNDS > 0 and (left is None or left > 150):
          try:
            result = await _run_gate(session, before, session.instruction)
          except Exception as exc:  # ゲート不具合で提出を止めない
            await session.log(f"harness: gate skipped ({exc})")
        if result is not None:
          last_result = result
          if not result.ok:
            gate_failures += 1
          await session.log(
              "harness: gate "
              + ("passed" if result.ok else "failed")
              + f"; changed={result.changed[:20]}"
              + f" problems={result.problems}"
          )
        reason = None
        if done.stopped and done.stop_reason not in (
            "",
            "deadline reserve reached",
        ):
          reason = done.stop_reason
        elif done.stopped and attempt == 1 and reserve > STOP_BEFORE_SEC:
          reason = (
              "the first session reached its checkpoint reserve so the"
              " deliverable could be verified and finished"
          )
        elif not run.replies:
          reason = f"pi exited with code {done.code} before the model answered"
        elif result is not None and not result.ok:
          reason = "the deterministic pre-submission gate failed"
        if reason is None:
          break
        left = session.time_left()
        if attempt >= MAX_PI_RUNS:
          break
        if left is not None and left < MIN_RESUME_SEC:
          break
        if (
            result is not None
            and not result.ok
            and gate_failures > GATE_MAX_ROUNDS
            and not done.stopped
        ):
          break  # ゲート修正ラウンド上限。成果物はそのまま提出する
        prompt = _resume_prompt(
            session.instruction, reason, result, left or 0
        )
        await session.log(
            f"harness: resuming pi (attempt {attempt + 1}): {reason}"
        )
  if not total_replies and not (last_result is not None and last_result.changed):
    raise RuntimeError(
        f"pi exited with {last_done.code if last_done else '?'} before the"
        f" model answered: {last_done.stderr[-2000:] if last_done else ''}"
    )
  if not session.final_message:
    if last_result is not None and last_result.changed:
      return (
          "Deliverable file(s) written: "
          + ", ".join(last_result.changed[:20])
          + "."
      )
    return "(pi stopped without a final message)"
  return session.final_message
