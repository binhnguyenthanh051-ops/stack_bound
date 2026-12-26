# ADR-0001: stack_bound architecture

**Status:** accepted · 2026-11-10 · reviewed by the owner ([review record](../review/2026-11-10-ADR-0001.md)) · requirements [REQ-SB-001…504](../requirements/stack_bound.md) · idea [idea.md](../idea.md)

**Summary.** The linked ELF is the referee, and two witnesses (the binary and the compiler) must agree.
Function pointers are resolved by following values, and each stack is checked against a margin rule
(default 80%). Fifteen decisions (D1–D15) fix the design. Each one traces to requirements and tests.

## 1. Context

**Table 1.** What forces the design.

| Fact | Consequence for the design |
|---|---|
| High-water marks only see paths that ran (W40: 768 B stack, 856 B worst case) | Bound every path statically |
| GCC's call graph alone gave **552 B** for a **1256 B** path: the deepest frame sat behind a function pointer | Function pointers can never be dropped silently |
| Embedded code is full of callbacks, interrupt handlers installed at runtime, timers, driver tables | Function-pointer resolution is the core feature, not an add-on |
| Compilers, CPUs and RTOSes vary | Platform facts are data; the core stays neutral |
| Development builds always carry symbols and DWARF | Require them; no degraded mode |

## 2. Decisions at a glance

```mermaid
flowchart TB
  subgraph IN["Inputs"]
    ELF["D1 linked ELF<br/>inventory + referee"]
    WIT["D2 two witnesses<br/>binary · compiler"]
    PRO["D4 profiles + plugins"]
  end
  MOD["D3 neutral model<br/>keyed by address"]
  subgraph RES["Resolve"]
    SITE["D5 find indirect sites"]
    TIER["D6 tiers follow values"]
    VAL["D7 value tracking<br/>repeat until stable"]
    REC["D8 recursion: SCCs"]
  end
  STK["D9 stack model<br/>tasks + main stack"]
  CHK["D10 check<br/>margin 80% default"]
  REP["D11 report · D12 exclusions"]
  ELF --> MOD
  WIT --> MOD
  PRO --> MOD
  MOD --> SITE --> TIER --> VAL --> REC --> STK --> CHK --> REP
  classDef key fill:#2b2320,stroke:#2b2320,color:#f6efe6
  classDef hot fill:#b35a3a,stroke:#b35a3a,color:#ffffff
  class MOD key
  class REP hot
```

**Figure 1.** Where each decision sits in the pipeline. D13 (implementation), D14 (validation) and D15
(repository) frame the whole tool.

## 3. Decisions

### D1. The linked ELF is the inventory and the referee

Every `STT_FUNC` symbol is a function. A function on an analysed path with no frame from any witness
is an **error, never 0 B**. The ELF must be unstripped and carry DWARF; otherwise the tool refuses.
The ELF is read directly, with no `objdump`.

*Rejected:* compiler output as the inventory (misses LTO, assembly and libraries without noticing);
a no-DWARF mode (no real user, more ways to be silently wrong).

### D2. Two witnesses, cross-checked

```mermaid
flowchart LR
  B["Binary witness<br/>max SP depth over every instruction<br/>calls · tail calls · indirect branches"] --> X{"Same functions?<br/>Same frames?<br/>Compiler = profile?"}
  G["Compiler witness<br/>GCC .su + .ci, optional"] --> X
  X -->|"all yes"| T["trusted"]
  X -->|"function sets differ"| E1["error: stale data"]
  X -->|"frames differ"| E2["use the larger, report it<br/>policy may make it an error"]
```

**Figure 2.** The cross-check. A register-loaded SP fails unless a profile gives that frame. A tail call
counts `max(caller, callee)`, not the sum. Real examples:
[How it reads Thumb-2](../how-it-reads-thumb2.md) §1.

*Rejected:* compiler data with disassembly only as a fallback (one source can be stale unnoticed);
binary only (loses the compiler's exact view and its record of indirect calls).

### D3. One neutral model, functions keyed by address

**Table 2.** The model (a versioned JSON schema any toolchain can feed).

| Entity | Key | Holds |
|---|---|---|
| function | ELF address, Thumb bit cleared | size, DWARF file/line/column, frame per witness |
| edge | caller, callee | kind (call, tail call, indirect) + provenance (witness, tier) |
| site | function + instruction address | an indirect call waiting for targets |
| stack | entry point | configured size, its source |
| unknown | the thing not seen | why it blocks the result |

Compiler data joins on **(file, line, column, name)** from DWARF, so same-name statics and GCC clones
(`.constprop.N`, `.isra.N`) map exactly. *Rejected:* keying by name.

### D4. Profiles hold facts, plugins hold logic

```mermaid
flowchart LR
  CPU["CPU profile<br/>exception frames, alignment"] --> RT["RTOS profile<br/>switch frame, interrupt model,<br/>task + callback APIs"]
  RT --> TC["Toolchain profile<br/>compiler version, library frames"]
  TC --> PR["Project file<br/>margin, entries, annotations"]
```

**Figure 3.** Profile layers (TOML, numbers and names only); later layers override, and the report shows
which layer set each value. Unknown keys are errors. Frontends, decoders, resolvers and reporters are
plugins found through Python entry points, built-ins included.

*Rejected:* a Python config (can't be reviewed as data); hard-coded platform tables.

### D5. Every indirect call site is found by both witnesses

**Table 3.** How a write to `pc` is classified.

| Instruction pattern | Classified as |
|---|---|
| `blx rN`, `bx rN` (not `lr`), `ldr pc, …` / `mov pc, …` outside the patterns below | **indirect site** `(function, address)` |
| `cmp` + `bhi` + `tbb`/`tbh [pc, rN]` or a `ldr pc, [pc, rN, lsl #2]` table | switch inside the function |
| `ldr pc, [sp], …` / `pop {…, pc}` after a prologue that pushed `lr` | return |

A site the binary finds but the compiler witness doesn't report is an error.

### D6. Function-pointer targets come from tiers that follow values; types only filter

```mermaid
flowchart TB
  A["All functions in the ELF"] --> B["Address-taken: tier 5"]
  B --> C["Type-compatible: tier 4"]
  C --> D["Bound by value: tiers 1–3<br/>const data · .data · value tracking"]
  classDef hot fill:#b35a3a,stroke:#b35a3a,color:#ffffff
  class D hot
```

**Figure 4.** The funnel. Tiers 1–3 follow values, so `void *` casts don't break them.

**Table 4.** The tiers.

| Tier | Source |
|---|---|
| 1 Const data | `.rodata`: a struct member over every instance of its DWARF type, arrays, vtables |
| 2 Initialised data | `.data` initial values stored in the ELF |
| 3 Value tracking | registration and store sites (D7) |
| 4 Type match | DWARF prototype over the address-taken set |
| 5 Address-taken | data words, literal-pool loads, `movw/movt`, `adr` |
| Listed | annotation, checked against tier 5 and the type |

- Annotations name a **rule** (`binding = "ipc_port_if_t.transact"`), not a list, wherever possible.
- Type never removes a target found by tiers 1–3. A prototype mismatch is reported as a **type-punned call**.
- A listed target that isn't address-taken or isn't type-compatible is an error. A plausible missing one is a warning.
- Project policy `max_fallback` sets the lowest tier allowed. Every edge carries its tier.

*Rejected:* types first (breaks on casts); manual lists only (go stale); points-to analysis (heavy).

### D7. Value tracking: registration and store sites, repeated until nothing changes

```mermaid
flowchart LR
  R["Registration rule<br/>API · argument · member · runs_on"] --> S["Every call site<br/>direct or newly resolved"]
  S --> V["Value of the argument<br/>constant propagation in the caller"]
  V --> W{"DWARF call-site value<br/>agrees?"}
  W -->|yes| N["new target"]
  W -->|no| X["error"]
  N -->|"new edges may expose<br/>new registration calls"| S
```

**Figure 5.** The loop runs until an iteration adds nothing. It terminates because targets come from a
finite set.

```toml
[[register]]
api = "Cy_SysInt_Init"
param = 2
runs_on = "isr"        # self · a named task (timer) · isr
```

Constant propagation covers `ldr =`, `adr`, `movw/movt` and constant `add`/`sub`. Values passed straight
through from an argument are followed into callers, up to a set depth. A struct-member argument is found
on the stack (`add rN, sp, #k`), in a global, or in const data. `binding = "var:s_cb"` tracks stores.
`runs_on` decides the stack the callee is charged to (D9). RTOS and HAL profiles ship the standard rules.

### D8. Recursion: strongly connected components, depth by annotation

Cycles are found after resolution (Tarjan). An unannotated cycle is an error listing its edges with
provenance, so a cycle created only by a tier-4/5 edge shows as such.

```text
cost = max_depth × most_expensive_simple_cycle (Johnson) + most_expensive_exit
       above the SCC size cap: max_depth × sum_of_frames  (labelled over-estimate)
```

### D9. The stack model: task stacks and one main stack per core

```mermaid
flowchart TB
  subgraph T["Task stacks"]
    T1["each task<br/>deepest path + switch frame"]
    T2["timer task<br/>loop + deepest timer callback"]
    T3["idle task<br/>loop + idle hook"]
  end
  subgraph M["Main stack, per image"]
    M1["reset path → main()"]
    M2["interrupt chain<br/>Σ deepest handler per priority level<br/>+ one exception frame per level"]
  end
```

**Figure 6.** What is analysed. Tasks come from task-creation calls (D7); the vector table and `isr`
registrations give the handlers; linker symbols give the main stack's size.

**Table 5.** The RTOS profile's interrupt model sets the main-stack combination.

| Interrupt model | Main stack required |
|---|---|
| Separate stack, interrupts masked until the scheduler starts (FreeRTOS on Cortex-M) | `max(pre-scheduler path, interrupt chain)` |
| Separate stack, interrupts possible before the scheduler | `pre-scheduler path + interrupt chain` |
| Shared: interrupts run on the task's stack | chain added to **every task** |

An unknown priority gets its own level (safe). Multi-core parts are analysed one image at a time.

### D10. The check: a margin rule, a recommended size, oversized stacks

```text
pass        if  required ≤ margin_rule × configured      margin_rule default 0.80, per project
recommended =   ⌈required / margin_rule⌉ rounded up to the profile's alignment (also in words)
OVERSIZED   if  margin > oversized_above                  warning, not failure
```

### D11. The report

**Table 6.** Report contents and exit codes.

| Part | Content |
|---|---|
| Per stack | required · configured · margin · recommended · status · worst path with frames and edge provenance |
| Assumptions | every annotation, exclusion and profile value, with its layer |
| Formats | text · JSON (versioned schema, also the baseline) · SARIF · HTML (from the JSON; addendum §9) |
| Diff | per-stack change and the changed path, against a baseline JSON |
| Reproducibility | ELF SHA-256 · tool version · profile names and versions |
| Exit codes | `0` pass · `1` check failed · `2` analysis error · `3` usage error |

### D12. Exclusions for paths that can't run together

An optional annotation lists path pairs that never occur together, each with a reason. The walk never
combines them, and the report lists each one. The tool doesn't try to prove them.

### D13. Implementation

**Table 7.** Building blocks.

| Need | Choice | Rejected |
|---|---|---|
| ELF + DWARF | `pyelftools` | parsing `readelf` text |
| Instructions | `capstone` (structured, many ISAs) | parsing `objdump -d` text (varies by version and vendor) |
| Profiles | `tomllib` (standard library) | YAML (extra dependency) |
| Compiler output | real parsers, strict, chosen by compiler version | regular expressions |
| Tests | `pytest` | — |

Python 3.11+.

### D14. Validation: a corpus with golden results and measured stacks

```mermaid
flowchart LR
  P["Corpus program<br/>one behaviour each"] --> B["Build<br/>-O0 · -O2 · -Os<br/>every supported compiler"]
  B --> G["Golden check<br/>frames · edges · targets"]
  B --> Q["QEMU run<br/>painted stack"]
  Q --> I{"static ≥ measured<br/>for every entry?"}
```

**Figure 7.** Two checks per program. Behaviours: const struct, dispatch array, callback argument,
returned pointer, runtime registration, `void *` cast, indirect tail call, pointer to a `static`
function, stack struct then registered, recursion, `switch` table, inline asm, virtual methods,
`std::function`.

### D15. Its own repository, used as a submodule

```mermaid
flowchart LR
  SB["stack_bound repo<br/>core · profiles · corpus · CI · tags"] -->|"git submodule, pinned"| C["Consumer repo<br/>tools/stack_bound"]
  C --- PF["Consumer's own files<br/>project file · annotations · margin"]
```

**Figure 8.** The tool holds no consumer content. It runs as `python -m stack_bound`, installed or with
`src/` on `PYTHONPATH`.

*Rejected:* `pip install` from a tag (not in `tools/`, awkward to edit); a plain clone (no pinned version).

## 4. Consequences

**Table 8.** What this design buys and costs.

| | Consequence |
|---|---|
| + | Every number comes with its path and its assumptions; nothing is dropped silently |
| + | Function pointers become the strongest part: bindings follow values and are checked against the binary |
| + | Compiler-independent (binary witness), precise where the compiler helps; changing options is safe |
| + | New platforms are data first, plugins second; the core doesn't change |
| − | More to build than a script: ELF/DWARF reader, decoder, value tracking, QEMU corpus |
| − | Wrong profiles give wrong bounds, so profiles cite their source |
| − | Over-estimates paths that never run together, unless excluded |
| − | Strict: new sites, cycles and unknown functions fail until handled (intended) |

## 5. Alternatives considered

**Table 9.** Overall approaches.

| Option | Why not |
|---|---|
| GCC-only script (`.su` + `.ci`) | One compiler; drops indirect calls; blind to assembly and LTO gaps |
| Disassembly only | No second witness; loses the compiler's record of indirect calls |
| Extend `avstack.pl` / puncover | Silent drops are built into their design |
| AbsInt StackAnalyzer | Stronger on feasibility, but licensed and closed; named in the docs as the industrial answer |
| Runtime measurement only | Sees only paths that ran; kept as the cross-check (D14) and last line of defence |

## 6. Spike: GCC 14.2.1 output

**Table 10.** Questions checked on traveo-body-domain Node B (`proj_cm7`, `-g -Og`, DWARF 5) on
2026-11-10. Six files were recompiled with the project's flags plus `-fstack-usage
-fcallgraph-info=su`, into a scratch folder.

| Question | Result | Consequence |
|---|---|---|
| `.ci` edges carry the call-site location? | **Yes**, every edge incl. each `__indirect_call`: `secoc_rx.c:90:55` | Indirect sites are known **per call** (D5) |
| `static` functions in `.ci`? | `title: "<file>:<name>"`; externals by bare name | Same-name statics already separated |
| `.su` matches DWARF? | **Exactly**: `secoc_rx.c:68:20` = decl line 68, column 20 | Join key (file, line, column, name) (D3) |
| DWARF call-site values? | **Yes**: 57 in `can_task.c`, 40 in `secoc_rx.c` | Second witness for D7 is real |
| Tasks from DWARF alone? | **Yes**: entry address (+ Thumb bit), `384` words, buffer and TCB | Task discovery needs no list (D9) |

## 7. Open items

**Table 11.** Open after acceptance.

| Item | Next step |
|---|---|
| Spike only at `-Og` | Repeat at `-O2`/`-Os` in the corpus; count surviving call-site values |
| Model and report schemas | Decide both (versioned) before the first plugin |
| Coverage gates | None yet: add an area's prefix to `[tool.trace_report] gates` as it is implemented |
| traveo ADR-0025 | Shrinks to the project's choices: profiles, margin, build-script gate, `LOG_EVT_TASK_STACK` |

## 8. Addendum 2026-11-11: the first real image

Slice 1 ran on its first consumer, traveo-body-domain Node A and Node B (MTB GCC 14.2.1, `-Og`,
`--gc-sections`). The corpus links without `-ffunction-sections`, so three things a vendor SDK always
does never appeared in it. Each one is now a rule under D3 (identity) or D9 (stacks).

**Table 12.** What a real image added (0.1.2).

| Seen | 0.1.1 did | Rule now | Req |
|---|---|---|---|
| 2002 `.su` entries name functions the linker removed (`--gc-sections`, an overridden weak default) | error: "stale compiler data?" | counted in the report, ignored: they can't be on a path. Stale data is REQ-SB-006's job (both witnesses) | REQ-SB-011 |
| A header's `static inline` is emitted per unit; GCC names it by the unit (`wflash_port.c:Cy_TrigMux_SwTrigger`), DWARF by the header | caller not found | match a static on its compile unit (`DW_AT_name` of the CU), then on the declaring file | REQ-SB-003 |
| The same inline survives in two units with one DWARF declaration | error: matches 2 functions | the `.su` file names the unit (`foo.su` ← `foo.c`); keep that unit's copy | REQ-SB-003 |
| Three `static StackType_t s_stack[]` in one image | **silent**: the last one read won | `file.c:name`; a bare name matching two objects is an error | REQ-SB-207 |

The last row broke rule 1 (no silent drops) and only a second consumer pattern exposed it. The first
three never change a number; the fourth could have.

## 9. Addendum 2026-11-11: an HTML report

The owner asked for the analysis as a page to read, not only as text. Every format renders one model,
the JSON report (`stack_bound.report/1`): `model()` is the only code that reads the analysis, and the
text, JSON and HTML renderers only format it. So the three can't disagree, and the HTML can be
regenerated from a saved JSON.

```mermaid
flowchart LR
  A["analysis<br/>results + project + ELF"] --> M["model()<br/>stack_bound.report/1"]
  M --> T["text<br/>stdout"]
  M --> J["--json FILE"]
  M --> H["--html FILE<br/>one page, no script"]
  classDef key fill:#2b2320,stroke:#2b2320,color:#f6efe6
  classDef hot fill:#b35a3a,stroke:#b35a3a,color:#ffffff
  class M key
  class H hot
```

**Figure 9.** One model, three renderings.

The page shows each stack as a bar (path, then switch frame, against the configured size, with the
margin line), each worst path as a waterfall (every frame starts where its caller's ends), and the
assumptions. Inline CSS only: no JavaScript, no web fonts, nothing fetched, so a report opens offline on
a bench PC and can be attached to a review record as is (REQ-SB-311).

**Table 13.** Alternatives for the HTML.

| Option | Verdict |
|---|---|
| Markdown report rendered by a docs tool (e.g. figure-docs) | *Rejected:* a second tool in the pipeline, and Mermaid loads from a CDN |
| Charts from a JS library (inline or CDN) | *Rejected:* a script in a report people archive; CDN needs a network |
| **HTML + CSS from the JSON model, no script** | **Chosen:** offline, diffable via its JSON, nothing to trust |

## 10. Addendum 2026-11-18: the main stack (proposed, for the owner's review)

D9 says *what* the main stack holds. Building it (REQ-SB-204..206) needed five choices D9 left open.

```mermaid
flowchart LR
  P["profile [main_stack]<br/>symbols · fixed priorities<br/>frame · interrupt model"] --> V["vector table<br/>word 0 = SP ✓ __StackTop<br/>word 1 = reset path<br/>words 2.. = handlers"]
  I["project [[isr]]<br/>handler · priority · reason"] --> L
  V --> L["levels<br/>known priority: deepest handler<br/>unknown: a level of its own"]
  L --> C{"interrupt model"}
  C -->|masked_until_scheduler| M["max(reset, chain)"]
  C -->|separate| S["reset + chain"]
  C -->|shared| T["chain added to every task"]
  classDef key fill:#2b2320,stroke:#2b2320,color:#f6efe6
  classDef hot fill:#b35a3a,stroke:#b35a3a,color:#ffffff
  class V key
  class C hot
```

**Figure 10.** Where each number comes from. Nothing about the main stack is typed in except the
priorities and runtime registrations, and both carry a reason.

**Table 14.** The choices.

| # | Choice | Alternatives and why not |
|---|---|---|
| 1 | Size = `__StackTop − __StackLimit`, symbol names in the **profile** (CMSIS GCC names) | A size in the project file: a second copy of the linker script's number, and it goes stale |
| 2 | **Vector word 0 must equal the stack-top symbol**, or it's an error | Trust the symbols alone: a renamed region would analyse the wrong stack without a word (rule 1) |
| 3 | The reset path starts at **vector word 1**, not a name | `entry = "Reset_Handler"` in the project: one more thing to keep right by hand |
| 4 | Runtime registrations and priorities are **listed** (`[[isr]]`, reason required), checked like `[[indirect]]`: the function exists and is address-taken | Value tracking of `Cy_SysInt_Init` (D7): the real answer, but not built yet. Priorities are runtime register writes that no ELF holds, so they stay annotations even after D7 |
| 5 | NMI / HardFault priorities are **fixed by the profile** by vector index; a project can't change them | Let the project set them: it would only ever be a mistake |

**Table 15.** Where the bound is knowingly pessimistic. Each one is safe, and the report states it.

| Over-estimate | Size | Could be tightened by |
|---|---|---|
| The first interrupt taken from a task pushes its frame on the **task's** stack (PSP), not the MSP. The chain still counts one frame for it | 108 B | Counting `levels − 1` frames when the model is `masked_until_scheduler`. Not done: the reset path can also be interrupted in the `separate` model |
| An unknown priority is its own level, so 9 handlers can nest 9 deep. The NVIC can't: TRAVEO T2G has 3 priority bits (8 levels) + NMI + HardFault | ≤ handlers − 10 levels | A profile `priority_levels` cap: chain = the deepest N levels. Worth it if Node A/B fail on frames alone |
| The extended (FPU) frame on every level | 72 B per level vs basic | Per-handler FPU use: needs the binary witness |

**Checked on both nodes (2026-11-18).** The FreeRTOS profile says `masked_until_scheduler`. That holds only if
no code enables interrupts before `vTaskStartScheduler()`. In both images, `Reset_Handler` starts with
`cpsid i`, and the only `cpsie i` is in `prvPortStartFirstTask`. Every other PRIMASK write restores a saved
value. The tool can't prove this, so it is a profile fact the project relies on. A project-level override
(stricter only: `separate`) is the obvious extension for a consumer that can't promise it.

**Corrected the same day.** PRIMASK never masks NMI or HardFault (priority < 0). A fault during start-up
stacks on the reset path, so the masked model is `max(reset path + the negative-priority levels, chain)`,
not `max(reset path, chain)`. The corpus case with only those two levels showed 224 B where 360 B can happen.

## 11. Addendum 2026-11-18: what the first two main stacks needed (proposed, for the owner's review)

Run on Node A (CM4) and Node B (CM7), the main-stack slice stopped at nine things the corpus didn't
have. Seven were silent-drop risks: the walk would have ended early, or a number would have come out
smaller. The owner chose disassembly over hand-listed callees for the first one.

**Table 16.** What the real images needed (REQ-SB-012 is new; the rest tighten 003 and 204–206).

| Seen | Risk | Rule now | Req |
|---|---|---|---|
| Node A's `Reset_Handler` is assembly; newlib's `_start`, `__libc_init_array` and libgcc have no `.su`/`.ci` | the walk stops before `main()`, **silently** | every walked function is disassembled (capstone, Thumb-2); direct `bl`/`b` out of it are edges; `blx rN`/`bx rN`/other `pc` writes are sites | REQ-SB-012 |
| A literal pool word `0xf800f000` decodes as `bl` | a made-up edge | only `$t` ranges (ARM mapping symbols) are decoded; no mapping symbols is an error | REQ-SB-012 |
| newlib's `_start` has `st_size` 0 | nothing decoded, **silently** | a size-0 function runs to the next function or the end of its section | REQ-SB-012 |
| Inline assembly in C (`Default_Fault_Handler`) and libcalls GCC emits itself (`__aeabi_uldivmod`) | `.ci` misses the call: a smaller number | edges are the **union** of both witnesses. Sites come from the compiler where it reports any, else from the binary | REQ-SB-012 |
| `_start` = `_mainCRTStartup` (two names, one address) | "not a function in the ELF" | every `STT_FUNC` name is kept as an alias | REQ-SB-002 |
| Node B's ITCM handler sits at **0**; 335 removed functions keep DWARF `low_pc` 0 | a dead function's declaration replaces a live one's | a DWARF entry joins only a function of its own name or alias | REQ-SB-003 |
| `startup_cm7.c` defines `cy_toolchain_init` **weak**; GCC names it `startup_cm7.c:cy_toolchain_init` | "not a function in the ELF" | for a *callee* with no static of that name in its unit, the unique global is the callee (a live caller can't call a removed static) | REQ-SB-003 |
| Node A's NMI vector is `0x0000000D` (boot ROM) | the ELF can't show its depth | `[[vector]] index, bytes, reason`: stated depth for a vector outside the image; an entry on a slot that holds a function is an error | REQ-SB-204 |
| 7 of 8 NVIC mux handlers are never enabled | 7 extra levels ≈ 7 × (312 + 108) B | `[[isr]] enabled = false` with a reason: off the chain, listed in the report; not allowed for NMI/HardFault or for runtime registrations | REQ-SB-205 |

**Table 17.** Alternatives for the first row.

| Option | Verdict |
|---|---|
| **Disassemble, direct edges only, frames still annotated** | **Chosen:** small, decodes what is there, fails on what it can't read. The first piece of D2's binary witness |
| `calls = [...]` in the `[frames]` annotation | *Rejected:* a hand-written list that goes stale without a word |
| Start the reset path at `main()` | *Rejected:* leaves start-up and C-library init out of the bound |
| The full binary witness now (SP tracking, REQ-SB-004) | *Deferred:* it also gives frames, so the `[frames]` annotations go away. Its own slice |

A `b` out of a function counts as a call (sum), not as a tail call (max, REQ-SB-009). Without SP tracking the
tool can't prove that the frame was popped first, so it takes the safe side.

**Result (both app images, MTB GCC 14.2.1, `-Og`).** Node A: main stack 896 B of 4096 B (22 %), reset path
296 B, five levels. Node B: 892 B of 4096 B (22 %), reset path 360 B. On both, the CAN handler at
priority 5 (312 B) is the deepest level, and the exception frames are 540 B of the chain. The task bounds
didn't change when every walked function was disassembled, so no libcall was missing on a task path.

**Related:** [idea](../idea.md) · [How it reads Thumb-2](../how-it-reads-thumb2.md) ·
[requirements](../requirements/stack_bound.md) · [style guide](../style-guide.md)
