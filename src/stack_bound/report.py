"""Reports. One model (JSON, versioned schema), three renderings: text, JSON, HTML.

`model()` is the only place that reads the analysis; `text()` and `html()` render the model, so the
formats can't disagree (ADR-0001 D11, addendum 2026-11-11).
"""
from __future__ import annotations

import html as _html
import json as _json

from stack_bound import __version__
from stack_bound.analyze import Analysis, Step
from stack_bound.elfread import Image
from stack_bound.project import Project

SCHEMA = "stack_bound.report/1"
WORD = 4                                        # bytes per stack word in the "w" column
# What this version can't check yet: stated in every report, so "all stacks pass" never
# reads as covering it.
NOT_ANALYSED = ["main stack: a handler registered at runtime counts only if it is listed as [[isr]]; "
                "finding registrations by value tracking (ADR-0001 D7) is not implemented yet"]


def _path(steps: list[Step]) -> list[dict]:
    out = []
    for i, s in enumerate(steps):
        edge = "entry" if i == 0 else ("listed" if s.via.startswith("listed") else "call")
        out.append({"function": s.fn.name, "frame": s.fn.frame, "frame_source": s.fn.frame_source,
                    "edge": edge, "reason": s.via if edge == "listed" else None})
    return out


def model(image: Image, project: Project, analysis: Analysis) -> dict:
    """The report as plain data: every number and string any rendering shows."""
    # @impl REQ-SB-304 : per stack: required, configured, margin, recommended, status, worst path
    # @impl REQ-SB-309 : records the ELF SHA-256, tool version and profile name/version
    # (part of REQ-SB-306: text and JSON with a versioned schema; SARIF comes later)
    p = project.profile
    stacks = []
    for r in analysis.tasks:
        stacks.append({"kind": "task", "entry": r.entry, "required": r.required, "path_bytes": r.path_bytes,
                       "switch_bytes": r.switch_bytes, "chain_bytes": r.chain_bytes, "configured": r.configured,
                       "configured_from": r.configured_from, "used": r.used, "recommended": r.recommended,
                       "recommended_words": r.recommended // WORD, "status": r.status, "path": _path(r.path)})
    ms = analysis.main
    main = {"model": ms.model, "required": ms.required, "reset_bytes": ms.reset_bytes,
            "chain_bytes": ms.chain_bytes, "frame": ms.frame, "configured": ms.configured,
            "configured_from": ms.configured_from, "used": ms.used, "recommended": ms.recommended,
            "recommended_words": ms.recommended // WORD, "status": ms.status, "reset_path": _path(ms.reset_path),
            "levels": [{"priority": lv.priority, "handler": lv.handler, "depth": lv.depth,
                        "members": lv.members, "path": _path(lv.path)} for lv in ms.levels]}
    # @impl REQ-SB-305 : every assumption the result depends on is listed
    a = [{"kind": "indirect", "layer": "project",
          "text": f"indirect {i.function} -> {', '.join(i.targets)}: {i.reason}"} for i in project.indirect]
    a += [{"kind": "frame", "layer": "project", "text": f"frame {n} = {b} B: {src}"}
          for n, (b, src) in project.frames.items()]
    a.append({"kind": "profile", "layer": f"profile {p.name}",
              "text": f"switch frame {p.switch_fpu} B (FPU) / {p.switch_basic} B [profile {p.name}]: {p.source}"})
    a.append({"kind": "profile", "layer": f"profile {p.name}",
              "text": f"stack alignment {p.stack_alignment} B [profile {p.name}]"})
    a += [{"kind": "isr", "layer": "project",
           "text": (f"isr {i.handler} never enabled, not in the chain: {i.reason}" if not i.enabled else
                    f"isr {i.handler} at priority {'unknown (own level)' if i.priority is None else i.priority}: "
                    f"{i.reason}")} for i in project.isr]
    a += [{"kind": "vector", "layer": "project",
           "text": f"vector {v.index} outside the image: {v.bytes} B deep: {v.reason}"}
          for v in project.vectors.values()]
    a.append({"kind": "profile", "layer": f"profile {p.name}",
              "text": f"main stack {p.stack_top} - {p.stack_limit}, vectors {p.vectors}..{p.vectors_end}, "
                      f"exception frame {p.exception_frame} B per level, interrupt model {p.interrupt_model} "
                      f"[profile {p.name}]: {p.main_stack_source}"})
    a.append({"kind": "margin", "layer": project.margin_layer,
              "text": f"margin rule {project.margin_rule:.2f} [{project.margin_layer}]"})
    if image.not_linked:
        # @impl REQ-SB-011 : the ignored compiler entries are counted in the report
        a.append({"kind": "not_linked", "layer": "ELF",
                  "text": f"{len(image.not_linked)} compiler frame entries name functions not in the "
                          f"image (removed by the linker), ignored"})
    return {"schema": SCHEMA,
            "tool": {"name": "stack_bound", "version": __version__},
            "result": "fail" if any(s["status"] == "FAIL" for s in stacks + [main]) else "pass",
            "image": {"name": image.path.name, "sha256": image.sha256, "compiler": image.compiler},
            "profile": {"name": p.name, "version": p.version},
            "margin": {"rule": project.margin_rule, "layer": project.margin_layer},
            "stacks": stacks, "main_stack": main, "assumptions": a, "not_analysed": list(NOT_ANALYSED)}


def error_model(elf_name: str, messages: list[str]) -> dict:
    """An analysis error as a report, so an old result in the same file never survives it."""
    # @impl REQ-SB-311 : on an analysis error the JSON and HTML say so instead of keeping an old result
    return {"schema": SCHEMA, "tool": {"name": "stack_bound", "version": __version__},
            "result": "analysis error", "image": {"name": elf_name}, "errors": list(messages)}


def json(m: dict) -> str:
    return _json.dumps(m, indent=2) + "\n"


def text(m: dict) -> str:
    lines = [
        f"{m['tool']['name']} {m['tool']['version']} | {m['image']['name']} (sha256 {m['image']['sha256'][:12]}) "
        f"| {m['image']['compiler']}",
        f"profile {m['profile']['name']} v{m['profile']['version']} | margin: required <= "
        f"{m['margin']['rule']:.0%} of configured ({m['margin']['layer']})",
        "",
    ]
    w = max([18] + [len(s["kind"]) + len(s["entry"]) + 3 for s in m["stacks"]])   # name column
    lines.append(f"{'STACK':<{w}}{'REQUIRED':>10}{'CONFIGURED':>12}{'USED':>7}{'RECOMMENDED':>18}  STATUS")
    ms = m["main_stack"]
    for name, s in [(s["kind"] + " " + s["entry"], s) for s in m["stacks"]] + [("main stack", ms)]:
        rec = f"{s['recommended']} B ({s['recommended_words']} w)"
        lines.append(f"{name:<{w}}{s['required']:>8} B{s['configured']:>10} B"
                     f"{s['used']:>7.0%}{rec:>18}  {s['status']}")
    lines += [f"not analysed: {x}" for x in m["not_analysed"]]
    for s in m["stacks"]:
        chain = f" + {s['chain_bytes']} B interrupt chain" if s["chain_bytes"] else ""
        lines += ["", f"worst path, {s['kind']} {s['entry']} ({s['path_bytes']} B + {s['switch_bytes']} B "
                      f"switch frame{chain}, stack from {s['configured_from']}):"]
        lines += _text_path(s["path"])
    lines += ["", f"main stack: {ms['required']} B = {COMBINE[ms['model']]} (stack from {ms['configured_from']})",
              f"  reset path ({ms['reset_bytes']} B):"]
    lines += ["  " + x for x in _text_path(ms["reset_path"])]
    lines.append(f"  interrupt chain ({ms['chain_bytes']} B = deepest handler per level "
                 f"+ {ms['frame']} B exception frame per level, {len(ms['levels'])} levels):")
    for lv in ms["levels"]:
        prio = "priority ?" if lv["priority"] is None else f"priority {lv['priority']}"
        others = [x for x in lv["members"] if x != lv["handler"]]
        also = f"   (also: {', '.join(others)})" if others else ""
        lines.append(f"    {prio:<12} {lv['handler']} {lv['depth']} B + {ms['frame']} B{also}")
    lines += ["", "  ->  direct call    ~>  function-pointer target (from the [[indirect]] list)", "",
              "assumptions:"] + [f"  - {a['text']}" for a in m["assumptions"]]
    return "\n".join(lines) + "\n"


def _text_path(path: list[dict]) -> list[str]:
    out = []
    for st in path:
        arrow = {"entry": "   ", "call": " -> ", "listed": " ~> "}[st["edge"]]
        note = f"   [{st['reason']}]" if st["edge"] == "listed" else ""
        out.append(f"  {arrow}{st['function']} {st['frame']} B{note}")
    return out


# ---------------------------------------------------------------- HTML

def html(m: dict) -> str:
    """One self-contained page: inline CSS, no script, nothing fetched (ADR-0001 D11 addendum)."""
    # @impl REQ-SB-311 : self-contained HTML rendered from the JSON model
    e = _html.escape
    if m["result"] == "analysis error":
        return _error_page(m)
    rule = m["margin"]["rule"]
    title = f"Stack report · {m['image']['name']}"
    ms = m["main_stack"]
    fails = sum(1 for s in m["stacks"] + [ms] if s["status"] != "ok")
    n = len(m["stacks"]) + 1
    verdict = f"all {n} analysed stacks pass" if not fails else f"{fails} of {n} stacks fail"
    gaps = "".join(f"<li>{e(x)}</li>" for x in m["not_analysed"])

    rows = []
    for s in m["stacks"]:
        scale = max(s["configured"], s["required"]) or 1
        rows.append(
            f'<tr><td class="name"><a href="#{e(_anchor(s))}">{e(s["kind"])} <b>{e(s["entry"])}</b></a></td>'
            f'<td class="num">{s["required"]} B</td><td class="num">{s["configured"]} B</td>'
            f'<td class="num">{s["used"]:.0%}</td>'
            f'<td class="bar">{_bar(s, rule, scale)}</td>'
            f'<td class="num">{s["recommended"]} B <span class="dim">({s["recommended_words"]} w)</span></td>'
            f'<td>{_chip(s["status"])}</td></tr>')
    bar = {**ms, "path_bytes": ms["required"], "switch_bytes": 0}
    rows.append(
        f'<tr><td class="name"><a href="#main-stack"><b>main stack</b></a></td>'
        f'<td class="num">{ms["required"]} B</td><td class="num">{ms["configured"]} B</td>'
        f'<td class="num">{ms["used"]:.0%}</td>'
        f'<td class="bar">{_bar(bar, rule, max(ms["configured"], ms["required"]) or 1)}</td>'
        f'<td class="num">{ms["recommended"]} B <span class="dim">({ms["recommended_words"]} w)</span></td>'
        f'<td>{_chip(ms["status"])}</td></tr>')

    sections = [_stack_section(s, rule) for s in m["stacks"]] + [_main_section(ms, rule)]
    assumptions = "".join(f'<tr><td>{e(a["kind"])}</td><td>{e(a["text"])}</td><td class="dim">{e(a["layer"])}</td></tr>'
                          for a in m["assumptions"])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="{e(m['tool']['name'])} {e(m['tool']['version'])}">
<title>{e(title)}</title>
<style>{_CSS}</style></head>
<body><main>
<header>
<p class="eyebrow">stack_bound report</p>
<h1>{e(m['image']['name'])}</h1>
<p class="verdict {'ok' if not fails else 'fail'}">{e(verdict)}: required ≤ {rule:.0%} of configured</p>
<dl class="meta">
<dt>ELF sha256</dt><dd><code>{e(m['image']['sha256'][:16])}…</code></dd>
<dt>Compiler</dt><dd>{e(m['image']['compiler'])}</dd>
<dt>Profile</dt><dd>{e(m['profile']['name'])} v{e(m['profile']['version'])}</dd>
<dt>Margin rule</dt><dd>{rule:.2f} <span class="dim">({e(m['margin']['layer'])})</span></dd>
<dt>Tool</dt><dd>{e(m['tool']['name'])} {e(m['tool']['version'])}</dd>
</dl>
<div class="gap"><b>Not analysed by this version</b><ul>{gaps}</ul></div>
</header>

<section>
<h2>1. Stacks</h2>
<div class="scroll"><table class="stacks">
<thead><tr><th>Stack</th><th class="num">Required</th><th class="num">Configured</th><th class="num">Used</th>
<th>Required against configured</th><th class="num">Recommended</th><th>Status</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<p class="caption"><b>Table 1.</b> Each bar is one stack. Dark: the deepest call path. Light: the context-switch
frame, red where it runs past the stack. Dashed line: the margin rule ({rule:.0%} of the stack). Solid line:
the configured size.</p>
</section>

<section>
<h2>2. Worst paths</h2>
{''.join(sections)}
</section>

<section>
<h2>3. Assumptions</h2>
<div class="scroll"><table class="assume"><thead><tr><th>Kind</th><th>Assumption</th><th>Set by</th></tr></thead>
<tbody>{assumptions}</tbody></table></div>
<p class="caption"><b>Table 2.</b> Everything the numbers depend on that the ELF can't show by itself.</p>
</section>

<footer>Generated by {e(m['tool']['name'])} {e(m['tool']['version'])} from report schema
<code>{e(m['schema'])}</code>. The same data as the text and JSON reports.</footer>
</main></body></html>
"""


def _error_page(m: dict) -> str:
    e = _html.escape
    items = "".join(f"<li><code>{e(x)}</code></li>" for x in m["errors"])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stack report · {e(m['image']['name'])} · analysis error</title>
<style>{_CSS}</style></head>
<body><main>
<header><p class="eyebrow">stack_bound report</p><h1>{e(m['image']['name'])}</h1>
<p class="verdict fail">analysis error: no result. Nothing here is a stack size.</p></header>
<section><h2>What stopped the analysis</h2><div class="gap"><ul>{items}</ul></div></section>
<footer>Generated by {e(m['tool']['name'])} {e(m['tool']['version'])} (report schema <code>{e(m['schema'])}</code>).</footer>
</main></body></html>
"""


def _anchor(s: dict) -> str:
    return f"{s['kind']}-{s['entry']}"


def _chip(status: str) -> str:
    cls = "ok" if status == "ok" else "fail"
    return f'<span class="chip {cls}">{_html.escape(status)}</span>'


def _pct(n: float, scale: int) -> str:
    return f"{100.0 * n / scale:.2f}%"


def _bar(s: dict, rule: float, scale: int) -> str:
    """Path + switch frame against the configured size, with the margin line."""
    label = (f"{s['path_bytes']} B path + {s['switch_bytes']} B switch frame = {s['required']} B "
             f"of {s['configured']} B configured")
    over = s["required"] > s["configured"]
    return (f'<div class="track" role="img" aria-label="{_html.escape(label)}" title="{_html.escape(label)}">'
            f'<span class="cfg" style="width:{_pct(s["configured"], scale)}"></span>'
            f'<span class="seg path{" over" if over else ""}" style="width:{_pct(s["path_bytes"], scale)}"></span>'
            f'<span class="seg switch{" over" if over else ""}" style="width:{_pct(s["switch_bytes"], scale)}"></span>'
            f'<span class="rule" style="left:{_pct(rule * s["configured"], scale)}"></span>'
            f'<span class="end" style="left:{_pct(s["configured"], scale)}"></span></div>')


def _stack_section(s: dict, rule: float) -> str:
    """The worst path as a waterfall: each frame starts where its caller's ends."""
    e = _html.escape
    scale = max(s["configured"], s["required"]) or 1
    lines, depth = [], 0
    for st in s["path"]:
        sym = {"entry": "", "call": "→", "listed": "⇒"}[st["edge"]]
        reason = (f'<div class="reason">function pointer, listed: {e(st["reason"].removeprefix("listed: "))}</div>'
                  if st["edge"] == "listed" else "")
        lines.append(
            f'<tr class="{e(st["edge"])}"><td class="edge">{sym}</td>'
            f'<td class="fn"><code>{e(st["function"])}</code>{reason}</td>'
            f'<td class="num">{st["frame"]} B</td><td class="num dim">{depth + st["frame"]} B</td>'
            f'<td class="wf">{_wf(depth, st["frame"], s, rule, scale, "path")}</td></tr>')
        depth += st["frame"]
    lines.append(
        f'<tr class="switch"><td class="edge">+</td><td class="fn">context-switch frame '
        f'<span class="dim">(profile)</span></td><td class="num">{s["switch_bytes"]} B</td>'
        f'<td class="num dim">{depth + s["switch_bytes"]} B</td>'
        f'<td class="wf">{_wf(depth, s["switch_bytes"], s, rule, scale, "switch")}</td></tr>')
    return f"""<article id="{e(_anchor(s))}">
<h3>{e(s['kind'])} <code>{e(s['entry'])}</code> {_chip(s['status'])}</h3>
<p class="sub">{s['required']} B required ({s['path_bytes']} B path + {s['switch_bytes']} B switch frame) of
{s['configured']} B, {s['used']:.0%} used. Stack from {e(s['configured_from'])}. Recommended:
<b>{s['recommended']} B ({s['recommended_words']} words)</b>.</p>
<div class="scroll"><table class="path"><thead><tr><th></th><th>Function</th><th class="num">Frame</th>
<th class="num">Depth</th><th>Where the stack goes</th></tr></thead>
<tbody>{''.join(lines)}</tbody></table></div>
</article>
"""


COMBINE = {"masked_until_scheduler": "max(reset path + NMI/HardFault levels, chain): other interrupts are masked "
                                     "until the scheduler starts",
           "separate": "reset path + chain: interrupts can come before the scheduler",
           "shared": "reset path only: interrupts run on the task's stack, so the chain is in every task"}


def _main_section(ms: dict, rule: float) -> str:
    """The main stack: the reset path as a waterfall, then one row per interrupt level."""
    e = _html.escape
    scale = max(ms["configured"], ms["required"]) or 1
    lines, depth = [], 0
    for st in ms["reset_path"]:
        sym = {"entry": "", "call": "→", "listed": "⇒"}[st["edge"]]
        lines.append(
            f'<tr class="{e(st["edge"])}"><td class="edge">{sym}</td><td class="fn"><code>{e(st["function"])}</code></td>'
            f'<td class="num">{st["frame"]} B</td><td class="num dim">{depth + st["frame"]} B</td>'
            f'<td class="wf">{_wf(depth, st["frame"], ms, rule, scale, "path")}</td></tr>')
        depth += st["frame"]
    levels, depth = [], 0
    for lv in ms["levels"]:
        prio = "?" if lv["priority"] is None else str(lv["priority"])
        others = ", ".join(x for x in lv["members"] if x != lv["handler"])
        size = lv["depth"] + ms["frame"]
        levels.append(
            f'<tr class="level"><td class="num">{e(prio)}</td><td class="fn"><code>{e(lv["handler"])}</code>'
            f'{f"<div class=reason>also at this level: {e(others)}</div>" if others else ""}</td>'
            f'<td class="num">{lv["depth"]} B + {ms["frame"]} B</td><td class="num dim">{depth + size} B</td>'
            f'<td class="wf">{_wf(depth, size, ms, rule, scale, "path")}</td></tr>')
        depth += size
    return f"""<article id="main-stack">
<h3>main stack {_chip(ms['status'])}</h3>
<p class="sub">{ms['required']} B required of {ms['configured']} B, {ms['used']:.0%} used:
{e(COMBINE[ms['model']])}. Stack from {e(ms['configured_from'])}. Recommended:
<b>{ms['recommended']} B ({ms['recommended_words']} words)</b>.</p>
<p class="sub">Reset path: <b>{ms['reset_bytes']} B</b>.</p>
<div class="scroll"><table class="path"><thead><tr><th></th><th>Function</th><th class="num">Frame</th>
<th class="num">Depth</th><th>Where the stack goes</th></tr></thead>
<tbody>{''.join(lines)}</tbody></table></div>
<p class="sub">Interrupt chain: <b>{ms['chain_bytes']} B</b>, the deepest handler of each priority level plus
a {ms['frame']} B exception frame per level, most urgent on top. "?" is a handler with no known priority: it
nests on its own level.</p>
<div class="scroll"><table class="path"><thead><tr><th class="num">Priority</th><th>Deepest handler</th>
<th class="num">Handler + frame</th><th class="num">Depth</th><th>Where the stack goes</th></tr></thead>
<tbody>{''.join(levels)}</tbody></table></div>
</article>
"""


def _wf(start: int, size: int, s: dict, rule: float, scale: int, kind: str) -> str:
    over = " over" if start + size > s["configured"] else ""
    return (f'<div class="track thin"><span class="cfg" style="width:{_pct(s["configured"], scale)}"></span>'
            f'<span class="seg {kind}{over} abs" style="left:{_pct(start, scale)};width:{_pct(size, scale)}"></span>'
            f'<span class="rule" style="left:{_pct(rule * s["configured"], scale)}"></span>'
            f'<span class="end" style="left:{_pct(s["configured"], scale)}"></span></div>')


_CSS = """
:root{--bg:#f6efe6;--card:#fffaf3;--ink:#2b2320;--dim:#7a6c63;--line:#e3d6c6;--key:#2b2320;--switch:#b9a796;
--track:#ece2d4;--rule:#b35a3a;--ok:#3f6e4f;--okbg:#e2ecdf;--fail:#a8321f;--failbg:#f6dcd4}
@media (prefers-color-scheme:dark){:root{--bg:#1d1916;--card:#26211d;--ink:#efe6da;--dim:#a8998c;--line:#3b332d;
--key:#efe6da;--switch:#7d6e61;--track:#332c26;--rule:#e08a66;--ok:#8fc29f;--okbg:#25372b;--fail:#f08f78;--failbg:#45251d}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1080px;margin:0 auto;padding:32px 16px 48px}
h1{font-family:Georgia,"Times New Roman",serif;font-weight:500;font-size:2rem;margin:.1em 0 .2em}
h2{font-family:Georgia,"Times New Roman",serif;font-weight:500;font-size:1.35rem;margin:2em 0 .6em}
h3{font-size:1.05rem;margin:1.6em 0 .3em;display:flex;gap:.6em;align-items:center;flex-wrap:wrap}
code{font-family:ui-monospace,"Cascadia Mono",Consolas,monospace;font-size:.92em}
.eyebrow{text-transform:uppercase;letter-spacing:.08em;font-size:.75rem;color:var(--dim);margin:0}
.verdict{font-weight:600;margin:.2em 0 1em}.verdict.ok{color:var(--ok)}.verdict.fail{color:var(--fail)}
.meta{display:grid;grid-template-columns:max-content 1fr;gap:.2em 1em;background:var(--card);border:1px solid var(--line);
border-radius:10px;padding:12px 16px;margin:0}.meta dt{color:var(--dim)}.meta dd{margin:0;overflow-wrap:anywhere}
.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%}th,td{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
tbody tr:last-child td{border-bottom:0}th{font-size:.8rem;color:var(--dim);font-weight:600}
.num{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}.dim{color:var(--dim)}
.name a{color:inherit;text-decoration:none}.name a:hover{text-decoration:underline}
td.bar{min-width:220px;width:34%;vertical-align:middle}td.wf{min-width:200px;width:36%;vertical-align:middle}
.track{position:relative;height:16px;background:transparent;display:flex}.track.thin{height:12px}
.track .cfg{position:absolute;left:0;top:0;bottom:0;background:var(--track);border-radius:3px}
.seg{position:relative;height:100%}.seg.path{background:var(--key)}.seg.switch{background:var(--switch)}
.seg.over{background:var(--fail)}.seg.abs{position:absolute;top:0;border-radius:2px;min-width:2px}
.track:not(.thin) .seg:first-of-type{border-radius:3px 0 0 3px}
.rule{position:absolute;top:-3px;bottom:-3px;border-left:2px dashed var(--rule)}
.end{position:absolute;top:-4px;bottom:-4px;margin-left:-2px;border-left:2px solid var(--ink)}
.chip{display:inline-block;padding:1px 9px;border-radius:999px;font-size:.78rem;font-weight:700;letter-spacing:.03em}
.chip.ok{background:var(--okbg);color:var(--ok)}.chip.fail{background:var(--failbg);color:var(--fail)}
.gap{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--rule);border-radius:10px;
padding:10px 16px;margin:12px 0 0}.gap ul{margin:.3em 0 0;padding-left:1.2em}.gap li{overflow-wrap:anywhere}
.caption{font-size:.85rem;color:var(--dim);margin:.5em 2px 0}
.sub{margin:.2em 0 .7em;color:var(--dim)}.sub b{color:var(--ink)}
td.edge{width:1.5em;color:var(--dim);text-align:center}tr.listed td.edge{color:var(--rule);font-weight:700}
.reason{font-size:.8rem;color:var(--dim);margin-top:2px}tr.switch td{color:var(--dim)}
footer{margin-top:3em;font-size:.8rem;color:var(--dim);border-top:1px solid var(--line);padding-top:1em}
@media print{body{background:#fff}.scroll,.meta{border-color:#ccc}}
"""
