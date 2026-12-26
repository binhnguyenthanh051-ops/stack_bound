"""Main-stack tests (REQ-SB-204..206, ADR-0001 D9 + addendum §10) on the corpus's isr.c.

isr.c frames (GCC -fstack-usage, read back from out/isr.su, never typed in by hand):
reset path Reset_Handler -> main -> clock_init; handlers in the vector table; can_rx_isr registered
at runtime. The expected numbers are written as sums of those frames, so a corpus rebuild that moves a
frame shows up as one changed .su line, not as a mystery.
"""
import dataclasses
import json
from pathlib import Path

import pytest

from stack_bound import analyze, elfread, gcc, project, report
from stack_bound.cli import main
from stack_bound.errors import AnalysisError

CORPUS = Path(__file__).parent / "corpus"
OUT = CORPUS / "out"
BASE = (CORPUS / "corpus.toml").read_text(encoding="utf-8")
FRAME = 108         # cortex-m-freertos: extended exception frame 104 B + 4 B alignment, per nesting level

# Priorities as a project would state them (lower number = more urgent, as on Cortex-M NVIC).
PRIORITIES = """
[[isr]]
handler = "can_rx_isr"
priority = 2
reason = "isr_register(3, can_rx_isr) in main (isr.c)"

[[isr]]
handler = "can_irq"
priority = 2
reason = "same level as the CAN RX handler"

[[isr]]
handler = "timer_irq"
priority = 2
reason = "same level as the CAN handlers"

[[isr]]
handler = "uart_irq"
priority = 5
reason = "below CAN"

[[isr]]
handler = "SVC_Handler"
priority = 7
reason = "FreeRTOS: configKERNEL_INTERRUPT_PRIORITY"

[[isr]]
handler = "PendSV_Handler"
priority = 7
reason = "FreeRTOS: configKERNEL_INTERRUPT_PRIORITY"

[[isr]]
handler = "SysTick_Handler"
priority = 7
reason = "FreeRTOS: configKERNEL_INTERRUPT_PRIORITY"
"""


def frames() -> dict[str, int]:
    """Frame per function name, from the corpus's .su files (isr.c names are unique)."""
    return {e.name: e.frame for e in gcc.load_dir(OUT).frames}


F = frames()
RESET = F["Reset_Handler"] + F["main"] + F["clock_init"]          # deepest pre-scheduler path
CAN = F["can_irq"] + F["can_copy"]                                # deepest handler at priority 2


def load_project(tmp_path, text: str) -> project.Project:
    p = tmp_path / "stack_bound.toml"
    p.write_text(text, encoding="utf-8")
    return project.load(p)


def analyse(tmp_path, text: str = BASE, **profile_changes) -> analyze.Analysis:
    proj = load_project(tmp_path, text)
    if profile_changes:
        proj.profile = dataclasses.replace(proj.profile, **profile_changes)
    return analyze.run(elfread.load(OUT / "corpus.elf"), gcc.load_dir(OUT), proj)


def levels(result) -> dict:
    """{priority (None = unknown): (handler, depth)}; unknown levels keyed by handler instead."""
    return {(lv.priority if lv.priority is not None else ("?", lv.handler)): (lv.handler, lv.depth)
            for lv in result.levels}


# ---------------------------------------------------------------- REQ-SB-204: what and against what

def test_the_profile_names_the_main_stack_the_vector_table_and_the_frame():
    prof = project.load_profile("cortex-m-freertos")
    assert (prof.stack_top, prof.stack_limit) == ("__StackTop", "__StackLimit")
    assert (prof.vectors, prof.vectors_end) == ("__Vectors", "__Vectors_End")
    assert prof.exception_frame == FRAME
    assert prof.fixed_priority == {2: -2, 3: -1}                  # NMI, HardFault (vector index)
    assert prof.interrupt_model == "masked_until_scheduler"


def test_main_stack_size_comes_from_the_linker_symbols(tmp_path):
    # @test REQ-SB-204 : the configured size is __StackTop - __StackLimit, named in the result
    m = analyse(tmp_path).main
    assert m.configured == 0x800
    assert m.configured_from == "ELF symbols __StackTop - __StackLimit"


def test_the_reset_path_starts_at_the_reset_vector_and_holds_no_task(tmp_path):
    # @test REQ-SB-204 : the reset path is walked from vector 1, not from a name in the project
    m = analyse(tmp_path).main
    assert [s.fn.name for s in m.reset_path] == ["Reset_Handler", "main", "clock_init"]
    assert m.reset_bytes == RESET


def test_handlers_come_from_the_vector_table_once_each(tmp_path):
    # @test REQ-SB-204 : every non-zero vector from index 2 is a handler; a shared default counts once
    m = analyse(tmp_path).main
    names = [lv.handler for lv in m.levels]
    assert sorted(names) == sorted(["NMI_Handler", "HardFault_Handler", "Default_Handler", "SVC_Handler",
                                    "PendSV_Handler", "SysTick_Handler", "can_irq", "timer_irq", "uart_irq"])
    assert "Reset_Handler" not in names                           # vector 1 is the reset path, not a handler


def test_a_registered_handler_comes_from_an_isr_entry(tmp_path):
    # @test REQ-SB-204 : an [[isr]] entry adds a handler that isn't in the vector table
    m = analyse(tmp_path, BASE + PRIORITIES).main
    assert "can_rx_isr" in [h for lv in m.levels for h in lv.members]


@pytest.mark.parametrize("entry, message", [
    ('handler = "can_copy"\nreason = "x"', "can_copy is never address-taken"),
    ('handler = "no_such_isr"\nreason = "x"', "'no_such_isr': matches 0 functions in the ELF"),
    ('handler = "can_rx_isr"\nreason = " "', "an empty reason is not a reason"),
])
def test_an_isr_entry_is_checked_like_a_listed_pointer(tmp_path, entry, message):
    # @test REQ-SB-204 : a registered handler must exist and be address-taken, with a reason
    with pytest.raises(AnalysisError, match=message):
        analyse(tmp_path, BASE + "\n[[isr]]\n" + entry + "\n")


def test_the_initial_sp_must_be_the_top_of_the_main_stack(tmp_path):
    # @test REQ-SB-204 : vector 0 is checked against the stack-top symbol, so a wrong region is an error
    with pytest.raises(AnalysisError, match=r"vector 0 \(initial SP\) is 0x20001000, not __StackLimit \(0x20000800\)"):
        analyse(tmp_path, stack_top="__StackLimit")


def test_a_missing_linker_symbol_is_an_error_naming_it(tmp_path):
    # @test REQ-SB-204 : no guessed size: the profile's symbol must be in the ELF
    with pytest.raises(AnalysisError, match="main stack: symbol '__stack_end' not in the ELF"):
        analyse(tmp_path, stack_top="__stack_end")


def rom_vector(image, index: int, word: int) -> None:
    """Point one vector outside the image, like TRAVEO's NMI (0x0000000D, boot ROM)."""
    start = image.symbol("__Vectors") + 4 * index
    for n, (base, raw) in enumerate(image.loaded):
        if base <= start < base + len(raw):
            buf = bytearray(raw)
            buf[start - base:start - base + 4] = word.to_bytes(4, "little")
            image.loaded[n] = (base, bytes(buf))


def analyse_rom(tmp_path, text: str):
    image = elfread.load(OUT / "corpus.elf")
    rom_vector(image, 2, 0x0000000D)                              # NMI -> ROM
    return analyze.run(image, gcc.load_dir(OUT), load_project(tmp_path, text))


def test_a_vector_outside_the_image_is_an_error_until_annotated(tmp_path):
    # @test REQ-SB-204 : a handler the ELF can't show (ROM) is an error, never 0 B
    with pytest.raises(AnalysisError, match=r"vector 2 is 0x0000000d, which is not a function in the ELF"):
        analyse_rom(tmp_path, BASE)
    entry = '\n[[vector]]\nindex = 2\nbytes = 64\nreason = "boot ROM NMI handler: no NMI source enabled"\n'
    m = analyse_rom(tmp_path, BASE + entry).main
    [lv] = [lv for lv in m.levels if lv.priority == -2]           # still NMI's fixed level
    assert lv.handler == "vector 2 (0x0000000d)" and lv.depth == 64


def test_a_vector_annotation_must_name_an_external_vector(tmp_path):
    # @test REQ-SB-204 : a [[vector]] entry on a slot that holds a function is stale: an error
    entry = '\n[[vector]]\nindex = 3\nbytes = 0\nreason = "x"\n'
    with pytest.raises(AnalysisError, match=r"\[\[vector\]\] index 3: the vector is HardFault_Handler, a function"):
        analyse(tmp_path, BASE + entry)


# ---------------------------------------------------------------- REQ-SB-205: the interrupt chain

def test_the_chain_is_the_deepest_handler_per_level_plus_one_frame_per_level(tmp_path):
    # @test REQ-SB-205 : sum over priority levels of the deepest handler, plus one exception frame each
    m = analyse(tmp_path, BASE + PRIORITIES).main
    lv = levels(m)
    assert lv[2] == ("can_irq", CAN)                              # not can_irq + timer_irq + can_rx_isr
    assert lv[7] == ("PendSV_Handler", F["PendSV_Handler"])
    assert lv[-2] == ("NMI_Handler", F["NMI_Handler"])            # fixed by the profile
    assert lv[-1] == ("HardFault_Handler", F["HardFault_Handler"])
    handlers = CAN + F["uart_irq"] + F["PendSV_Handler"] + F["NMI_Handler"] + F["HardFault_Handler"] \
        + F["Default_Handler"]
    assert len(m.levels) == 6                                     # -2, -1, 2, 5, 7, Default_Handler (unknown)
    assert m.chain_bytes == handlers + 6 * FRAME


def test_an_unknown_priority_is_its_own_level(tmp_path):
    # @test REQ-SB-205 : with no priorities given, every handler but the fixed two nests on its own
    m = analyse(tmp_path).main
    unknown = [lv for lv in m.levels if lv.priority is None]
    assert sorted(lv.handler for lv in unknown) == sorted(["Default_Handler", "SVC_Handler", "PendSV_Handler",
                                                           "SysTick_Handler", "can_irq", "timer_irq", "uart_irq"])
    handlers = sum(F[n] for n in ["Default_Handler", "SVC_Handler", "PendSV_Handler", "SysTick_Handler",
                                  "timer_irq", "uart_irq", "NMI_Handler", "HardFault_Handler"]) + CAN
    assert m.chain_bytes == handlers + 9 * FRAME


def test_a_handler_whose_line_is_never_enabled_leaves_the_chain(tmp_path):
    # @test REQ-SB-205 : enabled = false (with its reason) drops a vector-table handler's level
    entry = '\n[[isr]]\nhandler = "uart_irq"\nenabled = false\nreason = "NVIC line never enabled"\n'
    before, after = analyse(tmp_path).main, analyse(tmp_path, BASE + entry).main
    assert "uart_irq" not in [h for lv in after.levels for h in lv.members]
    assert after.chain_bytes == before.chain_bytes - F["uart_irq"] - FRAME


@pytest.mark.parametrize("entry, message", [
    ('handler = "uart_irq"\nenabled = false\npriority = 3\nreason = "x"', "a disabled handler has no priority"),
    ('handler = "can_rx_isr"\nenabled = false\nreason = "x"', "can_rx_isr: not in the vector table"),
    ('handler = "NMI_Handler"\nenabled = false\nreason = "x"', "NMI_Handler: priority -2 is fixed by the profile"),
])
def test_disabling_is_only_for_a_configurable_vector_table_handler(tmp_path, entry, message):
    # @test REQ-SB-205 : a fixed-priority exception can't be disabled; a registration isn't "disabled"
    with pytest.raises(AnalysisError, match=message):
        analyse(tmp_path, BASE + "\n[[isr]]\n" + entry + "\n")


def test_a_project_cant_override_a_fixed_priority(tmp_path):
    # @test REQ-SB-205 : NMI and HardFault priorities are architecture facts from the profile
    entry = '\n[[isr]]\nhandler = "NMI_Handler"\npriority = 3\nreason = "x"\n'
    with pytest.raises(AnalysisError, match="NMI_Handler: priority -2 is fixed by the profile"):
        analyse(tmp_path, BASE + entry)


# ---------------------------------------------------------------- REQ-SB-206: the combination

def test_freertos_masked_until_the_scheduler_takes_the_max(tmp_path):
    # @test REQ-SB-206 : interrupts masked before the scheduler: max(reset path + the levels masking
    # can't stop (NMI, HardFault: priority < 0), chain)
    m = analyse(tmp_path, BASE + PRIORITIES).main
    assert m.model == "masked_until_scheduler"
    unmaskable = sum(lv.depth + FRAME for lv in m.levels if lv.priority is not None and lv.priority < 0)
    assert unmaskable == F["NMI_Handler"] + F["HardFault_Handler"] + 2 * FRAME
    assert m.required == max(m.reset_bytes + unmaskable, m.chain_bytes)


def test_a_fault_during_start_up_stacks_on_the_reset_path(tmp_path):
    # @test REQ-SB-206 : with a tiny chain, the reset path + NMI + HardFault is what sets the size
    only_fixed = BASE + "".join(f'\n[[isr]]\nhandler = "{h}"\nenabled = false\nreason = "x"\n' for h in
                                ["Default_Handler", "SVC_Handler", "PendSV_Handler", "SysTick_Handler",
                                 "can_irq", "timer_irq", "uart_irq"])
    m = analyse(tmp_path, only_fixed).main
    assert [lv.priority for lv in m.levels] == [-2, -1]
    assert m.required == m.reset_bytes + m.chain_bytes                      # every level is unmaskable


def test_interrupts_before_the_scheduler_add_the_chain_to_the_reset_path(tmp_path):
    # @test REQ-SB-206 : a separate stack with interrupts live before the scheduler: reset path + chain
    m = analyse(tmp_path, BASE + PRIORITIES, interrupt_model="separate").main
    assert m.required == m.reset_bytes + m.chain_bytes


def test_a_shared_stack_adds_the_chain_to_every_task(tmp_path):
    # @test REQ-SB-206 : interrupts on the task's stack: the chain is added to every task
    plain = analyse(tmp_path, BASE + PRIORITIES)
    shared = analyse(tmp_path, BASE + PRIORITIES, interrupt_model="shared")
    chain = shared.main.chain_bytes
    for before, after in zip(plain.tasks, shared.tasks):
        assert after.required == before.required + chain
        assert after.chain_bytes == chain
    assert shared.main.required == shared.main.reset_bytes


def test_an_unknown_interrupt_model_is_refused(tmp_path):
    # @test REQ-SB-206 : the model is one of three named values, never a default
    with pytest.raises(AnalysisError, match="interrupt model 'nested' is not one of"):
        analyse(tmp_path, interrupt_model="nested")


# ---------------------------------------------------------------- the check and the report

def test_the_main_stack_is_checked_with_the_same_margin_rule(tmp_path):
    # @test REQ-SB-204 : required vs configured, with the project's margin rule
    m = analyse(tmp_path, BASE + PRIORITIES).main
    assert m.status == ("ok" if m.required <= 0.8 * m.configured else "FAIL")
    tight = analyse(tmp_path, "margin_rule = 0.2\n" + BASE + PRIORITIES).main
    assert tight.status == "FAIL"


def test_the_report_has_the_main_stack_and_no_longer_says_it_is_missing(tmp_path, capsys):
    p = tmp_path / "stack_bound.toml"
    p.write_text(BASE + PRIORITIES, encoding="utf-8")
    js = tmp_path / "r.json"
    rc = main([str(OUT / "corpus.elf"), "--su", str(OUT), "--project", str(p), "--json", str(js)])
    out = capsys.readouterr().out
    assert rc == 1                                                # task_b still fails
    assert "main stack" in out and "Reset_Handler" in out
    data = json.loads(js.read_text(encoding="utf-8"))
    assert data["main_stack"]["required"] == max(RESET, data["main_stack"]["chain_bytes"])
    assert not any(x.startswith("main stack (MSP)") for x in data["not_analysed"])
