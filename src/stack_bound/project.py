"""Project file and platform profile: TOML data, unknown keys refused (ADR-0001 D4)."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from stack_bound.errors import AnalysisError

PROFILES = Path(__file__).resolve().parent / "profiles"
DEFAULT_MARGIN = 0.80


@dataclass
class Task:
    entry: str
    stack_symbol: str = ""
    stack_bytes: int = 0
    fpu: bool = True


@dataclass
class Indirect:
    function: str
    targets: list[str]
    reason: str


@dataclass
class Isr:
    handler: str
    priority: int | None                    # None: not given, so the handler nests on its own level
    reason: str
    enabled: bool = True                    # False: its interrupt line is never enabled, so it never runs


@dataclass
class Vector:
    """A vector that points outside the image (e.g. a boot-ROM handler): its depth, stated."""
    index: int
    bytes: int
    priority: int | None
    reason: str


# How interrupts use the main stack (ADR-0001 D9, Table 5).
INTERRUPT_MODELS = ("masked_until_scheduler", "separate", "shared")


@dataclass
class Profile:
    name: str
    version: str
    source: str
    switch_fpu: int
    switch_basic: int
    stack_alignment: int
    # [main_stack] (REQ-SB-204..206)
    stack_top: str = ""
    stack_limit: str = ""
    vectors: str = ""
    vectors_end: str = ""
    exception_frame: int = 0
    fixed_priority: dict[int, int] = field(default_factory=dict)   # vector index -> priority
    interrupt_model: str = ""
    main_stack_source: str = ""


@dataclass
class Project:
    path: Path
    profile: Profile
    margin_rule: float
    margin_layer: str                        # "project" or "tool default"
    oversized_above: float | None
    tasks: list[Task] = field(default_factory=list)
    indirect: list[Indirect] = field(default_factory=list)
    frames: dict[str, tuple[int, str]] = field(default_factory=dict)    # name -> (bytes, source)
    isr: list[Isr] = field(default_factory=list)
    vectors: dict[int, Vector] = field(default_factory=dict)            # vector index -> annotation


def _check_keys(where: str, table: dict, allowed: set[str], required: set[str] = frozenset()) -> None:
    # @impl REQ-SB-402 : unknown keys in a profile or project file are errors
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise AnalysisError(f"{where}: unknown key(s) {', '.join(unknown)}")
    missing = sorted(required - set(table))
    if missing:
        raise AnalysisError(f"{where}: missing key(s) {', '.join(missing)}")


def load_profile(name: str) -> Profile:
    path = PROFILES / f"{name}.toml"
    if not path.is_file():
        known = ", ".join(sorted(p.stem for p in PROFILES.glob("*.toml")))
        raise AnalysisError(f"unknown profile '{name}' (known: {known})")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    _check_keys(path.name, data, {"name", "version", "source", "frame", "main_stack"},
                {"name", "version", "source", "frame", "main_stack"})
    frame = data["frame"]
    _check_keys(f"{path.name} [frame]", frame, {"switch_fpu", "switch_basic", "stack_alignment"},
                {"switch_fpu", "switch_basic", "stack_alignment"})
    ms = data["main_stack"]
    keys = {"source", "stack_top", "stack_limit", "vectors", "vectors_end", "exception_frame",
            "fixed_priority", "interrupt_model"}
    _check_keys(f"{path.name} [main_stack]", ms, keys, keys)
    if ms["interrupt_model"] not in INTERRUPT_MODELS:
        raise AnalysisError(f"{path.name}: interrupt model '{ms['interrupt_model']}' is not one of "
                            f"{', '.join(INTERRUPT_MODELS)}")
    return Profile(data["name"], data["version"], data["source"], frame["switch_fpu"],
                   frame["switch_basic"], frame["stack_alignment"],
                   stack_top=ms["stack_top"], stack_limit=ms["stack_limit"], vectors=ms["vectors"],
                   vectors_end=ms["vectors_end"], exception_frame=int(ms["exception_frame"]),
                   fixed_priority={int(k): int(v) for k, v in ms["fixed_priority"].items()},
                   interrupt_model=ms["interrupt_model"], main_stack_source=ms["source"])


def load(path: Path) -> Project:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    where = path.name
    _check_keys(where, data, {"profile", "margin_rule", "oversized_above", "task", "indirect", "frames", "isr", "vector"},
                {"profile", "task"})
    # @impl REQ-SB-301 : margin_rule defaults to 0.80; a project may override it
    margin = float(data.get("margin_rule", DEFAULT_MARGIN))
    if not 0.0 < margin <= 1.0:
        raise AnalysisError(f"{where}: margin_rule must be in (0, 1], got {margin}")
    proj = Project(path=path, profile=load_profile(data["profile"]), margin_rule=margin,
                   margin_layer="project" if "margin_rule" in data else "tool default",
                   oversized_above=data.get("oversized_above"))
    for i, t in enumerate(data["task"]):
        _check_keys(f"{where} task[{i}]", t, {"entry", "stack", "stack_bytes", "fpu"}, {"entry"})
        if ("stack" in t) == ("stack_bytes" in t):
            raise AnalysisError(f"{where} task[{i}] ({t['entry']}): give exactly one of 'stack' or 'stack_bytes'")
        proj.tasks.append(Task(t["entry"], t.get("stack", ""), int(t.get("stack_bytes", 0)), bool(t.get("fpu", True))))
    for i, e in enumerate(data.get("indirect", [])):
        _check_keys(f"{where} indirect[{i}]", e, {"function", "targets", "reason"}, {"function", "targets", "reason"})
        if not e["reason"].strip():
            raise AnalysisError(f"{where} indirect[{i}]: an empty reason is not a reason")
        proj.indirect.append(Indirect(e["function"], list(e["targets"]), e["reason"]))
    for name, spec in data.get("frames", {}).items():
        _check_keys(f"{where} frames.{name}", spec, {"bytes", "source"}, {"bytes", "source"})
        proj.frames[name] = (int(spec["bytes"]), spec["source"])
    for i, e in enumerate(data.get("isr", [])):
        # (part of REQ-SB-204: handlers registered at runtime, listed until value tracking (D7) finds them)
        _check_keys(f"{where} isr[{i}]", e, {"handler", "priority", "reason", "enabled"}, {"handler", "reason"})
        if not e["reason"].strip():
            raise AnalysisError(f"{where} isr[{i}] ({e['handler']}): an empty reason is not a reason")
        enabled = bool(e.get("enabled", True))
        if not enabled and "priority" in e:
            raise AnalysisError(f"{where} isr[{i}] ({e['handler']}): a disabled handler has no priority")
        proj.isr.append(Isr(e["handler"], int(e["priority"]) if "priority" in e else None, e["reason"], enabled))
    for i, e in enumerate(data.get("vector", [])):
        # (part of REQ-SB-204: a vector outside the image gets a stated depth, never 0 B by default)
        _check_keys(f"{where} vector[{i}]", e, {"index", "bytes", "priority", "reason"}, {"index", "bytes", "reason"})
        if not e["reason"].strip():
            raise AnalysisError(f"{where} vector[{i}]: an empty reason is not a reason")
        if int(e["index"]) in proj.vectors:
            raise AnalysisError(f"{where} vector[{i}]: index {e['index']} is given twice")
        proj.vectors[int(e["index"])] = Vector(int(e["index"]), int(e["bytes"]),
                                               int(e["priority"]) if "priority" in e else None, e["reason"])
    return proj
