"""Stand-ins for the public seams the app reaches, answering the way the seams do.

Each fake is handed to the bound context the way the gateway hands the real one
(``make_ctx(home, github_cli=..., turns=..., chat_launch=...)``), so a test drives the
app's own code through the shape of the seam and never through a private name:

* :class:`FakeGithubCli` is ``ctx.github_cli``: it records every argv the app asks
  for, holds each to the manifest's declared commands with the gateway's own matcher
  (``kiro_crew.apps.github_cli_commands.match``), and answers a scripted result per
  argv, as ``GithubCliSDK.run`` does (``returncode``, ``stdout``, ``stderr``,
  ``refused``, ``error``).
* :class:`FakeTurns` is ``ctx.turns``: ``pool()`` hands out a :class:`FakePool` whose
  ``run`` records its keyword arguments and answers a :class:`PooledTurn` (or raises
  what the test scripted).
* :class:`FakeChatLaunch` is ``ctx.chat_launch``: ``prepare`` records its arguments and
  answers a :class:`PreparedLaunch`, or raises a :class:`ChatLaunchRefused` with a code.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parents[1]


def declared_gh_commands() -> list[str]:
    return json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))["permissions"][
        "githubCli"
    ]


@dataclass(frozen=True)
class GhResult:
    """``GithubCliResult``'s shape."""

    returncode: int = 0
    stdout: str = ""
    stderr: str = ""
    command: str = ""
    refused: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.refused and not self.error and self.returncode == 0


class FakeGithubCli:
    """``ctx.github_cli``: scripted answers, every argv held to the declared commands."""

    def __init__(self, answer: Callable[[list[str], str | None], GhResult | str] | None = None):
        self.calls: list[dict[str, Any]] = []
        self._answer = answer or (lambda _args, _input: GhResult(stdout=""))

    def run(self, args, *, timeout=45.0, input_text=None, pin_host=""):
        from kiro_crew.apps import github_cli_commands as catalog

        argv = list(args)
        matched = catalog.match(argv, declared_gh_commands())
        self.calls.append(
            {
                "args": argv,
                "input_text": input_text,
                "pin_host": pin_host,
                "timeout": timeout,
                "command": matched.command.id if matched is not None else "",
            }
        )
        if matched is None:
            return GhResult(refused="command_not_allowed")
        answer = self._answer(argv, input_text)
        if isinstance(answer, str):
            answer = GhResult(stdout=answer)
        return GhResult(
            returncode=answer.returncode,
            stdout=answer.stdout,
            stderr=answer.stderr,
            command=matched.command.id,
            refused=answer.refused,
            error=answer.error,
        )


@dataclass(frozen=True)
class TurnEvent:
    kind: str
    title: str
    step: int


@dataclass(frozen=True)
class PooledTurn:
    reply: str
    resume: str = ""
    credits: float = 0.0
    turns: int = 0
    stopped: str = ""


class AgentTurnRefused(PermissionError):
    """The gateway's own refusal class name, with its message shape."""


@dataclass
class FakePool:
    owner: "FakeTurns"
    max_concurrent: int = 0

    async def run(self, text: str, **kwargs: Any) -> PooledTurn:
        self.owner.runs.append({"text": text, **kwargs})
        on_event = kwargs.get("on_event")
        for i, title in enumerate(self.owner.events, start=1):
            if on_event is not None:
                on_event(TurnEvent("tool", title, i))
        answer = self.owner.answer(text, kwargs)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, str):
            return PooledTurn(reply=answer)
        return answer


@dataclass
class FakeTurns:
    """``ctx.turns``: a pool whose tasks answer what the test scripted."""

    answer: Callable[[str, dict], PooledTurn | str | BaseException] = field(
        default=lambda _text, _kwargs: PooledTurn(reply="")
    )
    events: list[str] = field(default_factory=list)
    runs: list[dict[str, Any]] = field(default_factory=list)
    pools: list[int] = field(default_factory=list)
    oneshots: list[dict[str, Any]] = field(default_factory=list)
    oneshot_answer: Callable[[str], str | BaseException] = field(default=lambda _p: "")

    def pool(self, max_concurrent: int = 0) -> FakePool:
        self.pools.append(max_concurrent)
        return FakePool(self, max_concurrent)

    async def run_oneshot(self, prompt: str, *, label: str = "oneshot", on_behalf_of=None):
        self.oneshots.append({"prompt": prompt, "label": label})
        answer = self.oneshot_answer(prompt)
        if isinstance(answer, BaseException):
            raise answer
        return answer


@dataclass(frozen=True)
class PreparedLaunch:
    key: str
    folder_id: str = ""
    agent: str = ""
    resume: str = ""


class ChatLaunchRefused(PermissionError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass
class FakeChatLaunch:
    """``ctx.chat_launch``: ``prepare`` answers what the test scripted."""

    refuse: str = ""
    folder_id: str = "fold1"
    agent: str = "code-review-sage-reviewer"
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def prepare(self, key: str, *, resume: str = "") -> PreparedLaunch:
        self.calls.append({"key": key, "resume": resume})
        if self.refuse:
            raise ChatLaunchRefused(self.refuse)
        return PreparedLaunch(
            key=key,
            folder_id=self.folder_id,
            agent=self.agent if resume else "",
            resume=resume,
        )
