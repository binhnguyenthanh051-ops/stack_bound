"""Join the witnesses onto the ELF inventory, resolve function pointers, walk, and check each stack.

Slice 1: compiler witness only (GCC .su/.ci); function pointers resolved by a checked list
(tier "listed", ADR-0001 D6). The main stack (D9): reset path, vector table and listed [[isr]]
registrations. Value tracking and the binary witness come later.
"""
from __future__ import annotations

import math
from stack_bound.paths import base as path_base
from dataclasses import dataclass, field

from stack_bound.elfread import Function, Image
from stack_bound.errors import AnalysisError
from stack_bound import thumb
from stack_bound.gcc import INDIRECT, Witness
from stack_bound.project import INTERRUPT_MODELS, Project


@dataclass
class Step:
    fn: Function
    via: str            # "call" | "listed: <reason>" | "" for the entry


@dataclass
class StackResult:
    entry: str
    path: list[Step]
    path_bytes: int
    switch_bytes: int
    required: int
    configured: int
    configured_from: str
    used: float
    recommended: int
    status: str         # "ok" | "FAIL" | "OVERSIZED"
    chain_bytes: int = 0    # the interrupt chain, when interrupts run on the task's stack ("shared")


@dataclass
class Level:
    """One priority level of the interrupt chain: its deepest handler and every handler at that level."""
    priority: int | None    # None: unknown, so this handler is a level of its own
    handler: str            # the deepest handler at this level
    depth: int
    path: list[Step]
    members: list[str]


@dataclass
class MainStackResult:
    model: str              # the profile's interrupt model
    reset_path: list[Step]
    reset_bytes: int
    levels: list[Level]
    frame: int              # exception frame per nesting level
    chain_bytes: int
    required: int
    configured: int
    configured_from: str
    used: float
    recommended: int
    status: str


@dataclass
class Analysis:
    tasks: list[StackResult]
    main: MainStackResult


@dataclass
class Graph:
    calls: dict[int, list[tuple[int, str]]] = field(default_factory=dict)      # addr -> [(callee addr, via)]
    sites: dict[int, list[str]] = field(default_factory=dict)                  # addr -> indirect call locations
    unresolved: dict[int, list[str]] = field(default_factory=dict)             # addr -> callee titles not in ELF
    listed: dict[int, tuple[list[int], str]] = field(default_factory=dict)     # addr -> (targets, reason)
    scanned: dict[int, list[str]] = field(default_factory=dict)                # addr -> errors of its disassembly


def binary_edges(image: Image, g: Graph, fn: Function) -> list[str]:
    """Add the edges and sites the disassembly finds to a function on a path, once.

    Every walked function is decoded (ADR-0001 addendum §11). Edges are the union: the compiler's
    .ci misses calls in inline assembly (startup_cm7.c's Default_Fault_Handler) and the libgcc calls
    GCC emits itself (__aeabi_uldivmod), and a missing edge is a smaller number. Indirect sites come
    from the compiler where it reports any for the function (by source location; matching them to
    instruction addresses needs the full binary witness), else from the binary.
    Returns the scan's errors.
    """
    # @impl REQ-SB-012 : direct calls from the disassembly join the compiler's; a function with no
    # compiler data gets all its edges and sites from it
    if fn.addr not in image.functions:
        return []                                           # outside the image (a ROM vector)
    if fn.addr not in g.scanned:
        s = thumb.scan(image, fn)
        have = {addr for addr, _ in g.calls.get(fn.addr, [])}
        new = [(a, "call: binary") for a in s.calls if a not in have]
        if new:
            g.calls.setdefault(fn.addr, []).extend(new)
        if s.sites and fn.addr not in g.sites:
            g.sites[fn.addr] = list(s.sites)
        g.scanned[fn.addr] = s.errors
    return g.scanned[fn.addr]


def attach_frames(image: Image, witness: Witness, project: Project) -> None:
    """Compiler frames joined on DWARF (file, line, column, name); annotations for the rest."""
    # (part of REQ-SB-003: joined on DWARF (file, line, column, name); clones by name, not yet tested)
    errors = []
    for e in witness.frames:
        cands = image.by_decl(e.file, e.line, e.col, e.name)
        if not cands:
            cands = [f for f in image.by_name(e.name) if f.decl is None or f.decl[0] == e.file]
        if cands and all(f.unit for f in cands):
            # A static inline from a header has one copy per unit that emits it, all with the same
            # declaration; the .su file names the unit (foo.su <- foo.c), so keep that unit's copy.
            unit = e.where.rpartition(":")[0].removesuffix(".su")
            cands = [f for f in cands if f.unit.rpartition(".")[0] == unit]
        if not cands:
            # @impl REQ-SB-011 : compiled but not linked (--gc-sections, an overridden weak
            # definition): it can't be on any path, so it is counted, not an error. A function that
            # IS in the image and gets no frame still fails later (REQ-SB-002).
            image.not_linked.append(f"{e.file}:{e.name}")
            continue
        if len(cands) > 1:
            errors.append(f"{e.where}: {e.name} matches {len(cands)} functions in the ELF")
            continue
        cands[0].frame, cands[0].frame_source = e.frame, f"gcc .su ({e.file}:{e.line})"
    for name, (nbytes, source) in project.frames.items():
        fns = image.by_name(name)
        if len(fns) != 1:
            errors.append(f"{project.path.name} frames.{name}: matches {len(fns)} functions in the ELF")
            continue
        if fns[0].frame is not None:
            errors.append(f"{project.path.name} frames.{name}: already has a compiler frame "
                          f"({fns[0].frame} B); remove the annotation")
            continue
        fns[0].frame, fns[0].frame_source = nbytes, f"annotation: {source}"
    if errors:
        raise AnalysisError(errors)


def _candidates(image: Image, title: str) -> list[Function]:
    if ":" in title:                                    # GCC writes statics as "path:name"
        path, _, name = title.rpartition(":")
        base = path_base(path)
        # GCC names a static by the unit it was compiled in; a static inline from a header is
        # declared in the header, so match the compile unit first, then the declaring file.
        return ([f for f in image.by_name(name) if f.unit == base]
                or [f for f in image.by_name(name) if f.decl and f.decl[0] == base])
    return [f for f in image.by_name(title) if f.is_global] or image.by_name(title)


def _resolve_title(image: Image, title: str) -> Function | None:
    """The function a call goes to. Callees only: a removed caller's edges are dropped (REQ-SB-011)."""
    cands = _candidates(image, title)
    if not cands and ":" in title:
        # GCC also names a *weak* definition "unit:name". When the linker kept another unit's strong
        # definition, that is the one called: a live caller can't call a removed static, so with no
        # static of that name in the unit, the unique global is the callee (Node B: cy_toolchain_init).
        # (part of REQ-SB-003: a call to an overridden weak default reaches the linked definition)
        cands = [f for f in image.by_name(title.rpartition(":")[2]) if f.is_global]
    return cands[0] if len(cands) == 1 else None


def build_graph(image: Image, witness: Witness, project: Project) -> Graph:
    g = Graph()
    errors = []
    for e in witness.edges:
        srcs = _candidates(image, e.source)
        if not srcs:
            # @impl REQ-SB-011 : an edge out of a function the linker removed can't be on any path
            image.not_linked_edges += 1
            continue
        if len(srcs) > 1:
            errors.append(f"call graph: caller '{e.source}' matches {len(srcs)} functions in the ELF")
            continue
        src = srcs[0]
        if e.target == INDIRECT:
            # (part of REQ-SB-101: compiler sites by source location; instruction addresses need the binary witness)
            g.sites.setdefault(src.addr, []).append(e.loc)
            continue
        dst = _resolve_title(image, e.target)
        if dst is None:
            g.unresolved.setdefault(src.addr, []).append(e.target)
        else:
            g.calls.setdefault(src.addr, []).append((dst.addr, "call"))
    for ind in project.indirect:
        fns = image.by_name(ind.function)
        if len(fns) != 1:
            errors.append(f"indirect '{ind.function}': matches {len(fns)} functions in the ELF")
            continue
        targets = []
        for t in ind.targets:
            # (part of REQ-SB-114: the error half; the "missing plausible target" warning comes with tier 4)
            tf = image.by_name(t)
            if len(tf) != 1:
                errors.append(f"indirect '{ind.function}' -> '{t}': matches {len(tf)} functions in the ELF")
            elif tf[0].addr not in image.address_taken:
                errors.append(f"indirect '{ind.function}' -> '{t}': {t} is never address-taken, "
                              "so no pointer can hold it")
            else:
                targets.append(tf[0].addr)
        g.listed[fns[0].addr] = (targets, ind.reason)
    if errors:
        raise AnalysisError(errors)
    return g


def _walk(image: Image, g: Graph, entry: Function) -> tuple[int, list[Step]]:
    """Deepest path from entry. Errors for missing frames, unbound sites and cycles."""
    memo: dict[int, tuple[int, list[Step]]] = {}
    errors: list[str] = []
    seen_err: set[str] = set()

    def err(msg: str) -> None:
        if msg not in seen_err:
            seen_err.add(msg)
            errors.append(msg)

    def visit(fn: Function, via: str, stack: list[tuple[int, str]]) -> tuple[int, list[Step]]:
        addrs = [a for a, _ in stack]
        if fn.addr in addrs:
            # @impl REQ-SB-151 : a cycle is detected (on the resolved graph) and reported with its members
            # @impl REQ-SB-152 : an unannotated cycle is an error listing its edges with their provenance
            members = stack[addrs.index(fn.addr):] + [(fn.addr, via)]
            text = image.functions[members[0][0]].name
            for addr, how in members[1:]:
                text += f" -[{how.split(':')[0]}]-> {image.functions[addr].name}"
            err(f"recursion: {text} (annotate a depth bound or remove it)")
            return 0, []
        if fn.addr in memo:
            d, p = memo[fn.addr]
            return d, [Step(fn, via)] + p[1:]
        if fn.frame is None:
            # @impl REQ-SB-002 : a function on an analysed path with no frame is an error naming it
            err(f"{fn.name}: no frame from any witness (no .su; add a [frames] annotation with its source)")
        for title in g.unresolved.get(fn.addr, []):
            err(f"{fn.name} calls '{title}', which is not a function in the ELF")
        for m in binary_edges(image, g, fn):
            err(m)
        callees = list(g.calls.get(fn.addr, []))
        if fn.addr in g.sites:
            if fn.addr not in g.listed:
                err(f"{fn.name}: indirect call at {', '.join(g.sites[fn.addr])} has no binding "
                    "(add an [[indirect]] entry)")
            else:
                targets, reason = g.listed[fn.addr]
                callees += [(t, f"listed: {reason}") for t in targets]
        best, best_path = 0, []
        stack.append((fn.addr, via))
        for addr, how in callees:
            d, p = visit(image.functions[addr], how, stack)
            if d > best:
                best, best_path = d, p
        stack.pop()
        total = (fn.frame or 0) + best
        memo[fn.addr] = (total, [Step(fn, via)] + best_path)
        return memo[fn.addr]

    depth, path = visit(entry, "", [])
    if errors:
        raise AnalysisError(errors)
    return depth, path


def check_task(image: Image, g: Graph, project: Project, task, chain: int = 0) -> StackResult:
    fns = image.by_name(task.entry)
    if len(fns) != 1:
        raise AnalysisError(f"task '{task.entry}': matches {len(fns)} functions in the ELF")
    depth, path = _walk(image, g, fns[0])
    if task.stack_symbol:
        try:
            configured = image.object_size(task.stack_symbol)
        except AnalysisError as e:
            raise AnalysisError([f"task '{task.entry}': {m}" for m in e.messages]) from None
        src = f"ELF symbol {task.stack_symbol}"
    else:
        configured, src = task.stack_bytes, "project file"
    prof = project.profile
    switch = prof.switch_fpu if task.fpu else prof.switch_basic
    # @impl REQ-SB-202 : required = deepest path + the profile's switch frame for the task's FPU use
    # @impl REQ-SB-206 : with the "shared" interrupt model the chain is added to every task
    required = depth + switch + chain
    used, recommended, status = _verdict(required, configured, project)
    return StackResult(task.entry, path, depth, switch, required, configured, src, used, recommended, status,
                       chain)


def _verdict(required: int, configured: int, project: Project) -> tuple[float, int, str]:
    """(used, recommended, status) of one stack under the project's margin rule."""
    # @impl REQ-SB-302 : smallest size meeting the rule, rounded up to the profile's alignment
    align = project.profile.stack_alignment
    recommended = math.ceil(math.ceil(required / project.margin_rule) / align) * align
    used = required / configured if configured else math.inf
    # @impl REQ-SB-301 : a stack fails when required > margin_rule x configured
    status = "FAIL" if required > project.margin_rule * configured else "ok"
    if status == "ok" and project.oversized_above is not None and (1 - used) > project.oversized_above:
        status = "OVERSIZED"
    return used, recommended, status


def _function_at(image: Image, word: int, where: str) -> Function:
    fn = image.functions.get(word & ~1)
    if fn is None:
        raise AnalysisError(f"main stack: {where} is 0x{word:08x}, which is not a function in the ELF")
    return fn


def _handlers(image: Image, project: Project, words: list[int]) -> dict[tuple[int, int | None], Function]:
    """Every handler that runs on the main stack, keyed (address, priority); None = priority unknown.

    From the vector table (index 2 on; 0 and 1 are the initial SP and the reset path) and the
    project's [[isr]] entries. A function in several slots counts once per priority it runs at.
    """
    prof, errors = project.profile, []
    given: dict[int, int | None] = {}                       # [[isr]] entries: address -> priority
    disabled: set[int] = set()                              # [[isr]] enabled = false
    for isr in project.isr:
        fns = image.by_name(isr.handler)
        if len(fns) != 1:
            errors.append(f"isr '{isr.handler}': matches {len(fns)} functions in the ELF")
        elif not isr.enabled:
            disabled.add(fns[0].addr)
        else:
            given[fns[0].addr] = isr.priority
    handlers: dict[tuple[int, int | None], Function] = {}
    fixed: dict[int, int] = {}                              # address -> priority fixed by the profile
    configurable: set[int] = set()                          # in a slot whose priority the project sets
    for i in project.vectors:
        if not 2 <= i < len(words):
            errors.append(f"[[vector]] index {i}: not a handler slot (2..{len(words) - 1})")
        elif words[i] == 0:
            errors.append(f"[[vector]] index {i}: the vector is empty")
        elif (words[i] & ~1) in image.functions:
            errors.append(f"[[vector]] index {i}: the vector is {image.functions[words[i] & ~1].name}, a function "
                          "in the ELF; remove the entry (use [[isr]] for its priority)")
    for i, word in enumerate(words[2:], start=2):
        if word == 0:
            continue                                        # reserved or unused slot
        if i in project.vectors and (word & ~1) not in image.functions:
            # (part of REQ-SB-204: a vector outside the image (boot ROM) with the depth the project states)
            v = project.vectors[i]
            fn = Function(addr=word & ~1, size=0, name=f"vector {i} (0x{word:08x})", is_global=False,
                          frame=v.bytes, frame_source=f"annotation: {v.reason}")
            prio = prof.fixed_priority.get(i, v.priority)
            if i in prof.fixed_priority:
                fixed[fn.addr] = prio
            handlers[(fn.addr, prio)] = fn
            continue
        try:
            fn = _function_at(image, word, f"vector {i}")
        except AnalysisError as e:
            errors += e.messages
            continue
        if i in prof.fixed_priority:
            fixed[fn.addr] = prof.fixed_priority[i]
            handlers[(fn.addr, prof.fixed_priority[i])] = fn
        elif fn.addr in disabled:
            # @impl REQ-SB-205 : a handler whose line is never enabled (stated, with a reason) can't nest
            configurable.add(fn.addr)
        else:
            configurable.add(fn.addr)
            handlers[(fn.addr, given.get(fn.addr))] = fn
    in_table = {addr for addr, _ in handlers} | configurable
    for addr in sorted(disabled):
        name = image.functions[addr].name
        if addr in fixed and addr not in configurable:
            errors.append(f"isr '{name}': {name}: priority {fixed[addr]} is fixed by the profile; it can't be disabled")
        elif addr not in in_table:
            errors.append(f"isr '{name}': {name}: not in the vector table; a runtime registration is "
                          "never 'disabled', leave it out instead")
    for addr, prio in given.items():
        fn = image.functions[addr]
        if addr in fixed and prio is not None and (addr, prio) not in handlers:
            # @impl REQ-SB-205 : NMI and HardFault priorities are the architecture's, not the project's
            errors.append(f"isr '{fn.name}': {fn.name}: priority {fixed[addr]} is fixed by the profile")
        elif addr not in in_table:
            # (part of REQ-SB-204: a registered handler is checked like a listed pointer target)
            if addr not in image.address_taken:
                errors.append(f"isr '{fn.name}': {fn.name} is never address-taken, so nothing can register it")
            else:
                handlers[(addr, prio)] = fn
    if errors:
        raise AnalysisError(errors)
    return handlers


def check_main_stack(image: Image, g: Graph, project: Project) -> MainStackResult:
    """The main stack: the reset path and the interrupt chain, combined by the interrupt model."""
    prof = project.profile
    if prof.interrupt_model not in INTERRUPT_MODELS:
        raise AnalysisError(f"profile {prof.name}: interrupt model '{prof.interrupt_model}' is not one of "
                            f"{', '.join(INTERRUPT_MODELS)}")
    try:
        top, limit = image.symbol(prof.stack_top), image.symbol(prof.stack_limit)
        start, end = image.symbol(prof.vectors), image.symbol(prof.vectors_end)
    except AnalysisError as e:
        raise AnalysisError([f"main stack: {m}" for m in e.messages]) from None
    if end - start < 8:
        raise AnalysisError(f"main stack: {prof.vectors_end} - {prof.vectors} = {end - start} B, "
                            "less than the initial SP and the reset vector")
    words = [image.word(a) for a in range(start, end, 4)]
    if words[0] != top:
        # the region the symbols name must be the one the core starts on
        raise AnalysisError(f"main stack: vector 0 (initial SP) is 0x{words[0]:08x}, not {prof.stack_top} "
                            f"(0x{top:08x})")
    # @impl REQ-SB-204 : the size comes from the profile's linker symbols, never from a guess
    configured = top - limit
    if configured <= 0:
        raise AnalysisError(f"main stack: {prof.stack_top} - {prof.stack_limit} = {configured} B")
    # @impl REQ-SB-204 : the reset path is walked from vector 1; handlers from the table and [[isr]]
    reset = _function_at(image, words[1], "vector 1 (reset)")
    handlers = _handlers(image, project, words)

    # @impl REQ-SB-205 : the chain is, per priority level, the deepest handler plus one exception
    # frame; a handler with no known priority is a level of its own
    walked, errors = {}, []
    for key, fn in [((0, None), None)] + list(handlers.items()):
        try:
            if fn is None:                                  # the reset path, walked with the handlers
                reset_bytes, reset_path = _walk(image, g, reset)
            else:
                walked[key] = _walk(image, g, fn)
        except AnalysisError as e:                          # every handler's problems in one run
            errors += [m for m in e.messages if m not in errors]
    if errors:
        raise AnalysisError(errors)
    known: dict[int, list[tuple[int, int | None]]] = {}
    for key in handlers:
        if key[1] is not None:
            known.setdefault(key[1], []).append(key)
    levels = []
    for prio in sorted(known):
        deepest = max(known[prio], key=lambda k: walked[k][0])
        levels.append(Level(prio, handlers[deepest].name, *walked[deepest],
                            sorted(handlers[k].name for k in known[prio])))
    for key in sorted((k for k in handlers if k[1] is None), key=lambda k: handlers[k].name):
        levels.append(Level(None, handlers[key].name, *walked[key], [handlers[key].name]))
    chain = sum(lv.depth for lv in levels) + len(levels) * prof.exception_frame

    # @impl REQ-SB-206 : the combination follows the profile's interrupt model. Masking (PRIMASK)
    # never stops a negative priority (NMI -2, HardFault -1, ARMv7-M B1.5.4): those can stack on
    # the reset path even while everything else waits for the scheduler.
    unmaskable = sum(lv.depth + prof.exception_frame for lv in levels if lv.priority is not None and lv.priority < 0)
    required = {"masked_until_scheduler": max(reset_bytes + unmaskable, chain),
                "separate": reset_bytes + chain,
                "shared": reset_bytes}[prof.interrupt_model]
    used, recommended, status = _verdict(required, configured, project)
    return MainStackResult(prof.interrupt_model, reset_path, reset_bytes, levels, prof.exception_frame, chain,
                           required, configured, f"ELF symbols {prof.stack_top} - {prof.stack_limit}",
                           used, recommended, status)


def run(image: Image, witness: Witness, project: Project) -> Analysis:
    attach_frames(image, witness, project)
    g = build_graph(image, witness, project)
    errors: list[str] = []
    main = None
    try:
        main = check_main_stack(image, g, project)
    except AnalysisError as e:
        errors += [m if m.startswith("main stack") else f"main stack: {m}" for m in e.messages]
    chain = main.chain_bytes if main is not None and main.model == "shared" else 0
    results = []
    for t in project.tasks:
        try:
            results.append(check_task(image, g, project, t, chain))
        except AnalysisError as e:
            errors += [f"task {t.entry}: {m}" for m in e.messages]
    if errors:
        raise AnalysisError(errors)
    return Analysis(results, main)
