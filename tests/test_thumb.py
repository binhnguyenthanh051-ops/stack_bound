"""Call edges from the disassembly, for functions with no compiler data (ADR-0001 addendum §11).

The corpus's leaf.S: asm_caller (a bl to C, a blx r3, a literal word that is a bl if read as code),
asm_tail (a branch out of the function), asm_alias (a second name for asm_leaf).
"""
from pathlib import Path

import capstone
import pytest

from stack_bound import analyze, elfread, gcc, project, thumb
from stack_bound.cli import main

CORPUS = Path(__file__).parent / "corpus"
OUT = CORPUS / "out"
BASE = (CORPUS / "corpus.toml").read_text(encoding="utf-8")
ASM_FRAMES = """
[frames]
asm_caller = { bytes = 8, source = "leaf.S: push {r4, lr}" }
asm_leaf = { bytes = 12, source = "leaf.S: push {r4, r5, lr}" }
asm_tail = { bytes = 8, source = "leaf.S: push {r4, lr}" }
"""


@pytest.fixture(scope="module")
def image():
    return elfread.load(OUT / "corpus.elf")


def fn(image, name):
    [f] = image.by_name(name)
    return f


def test_a_second_name_for_an_address_is_the_same_function(image):
    # @test REQ-SB-002 : every STT_FUNC symbol is in the inventory, an alias included
    assert fn(image, "asm_alias") is fn(image, "asm_leaf")


def test_direct_calls_and_indirect_sites_come_from_the_disassembly(image):
    # @test REQ-SB-012 : bl targets are edges; blx rN is an indirect site at its address
    s = thumb.scan(image, fn(image, "asm_caller"))
    assert [image.functions[a].name for a in s.calls] == ["helper_b"]
    assert len(s.sites) == 1 and s.sites[0].endswith(" blx r3")
    assert s.errors == []


def test_a_literal_word_is_data_not_a_call(image):
    # @test REQ-SB-012 : only $t regions are decoded, so a data word that encodes a bl is no edge
    caller = fn(image, "asm_caller")
    pool = caller.addr + caller.size - 4
    md = capstone.Cs(capstone.CS_ARCH_ARM, capstone.CS_MODE_THUMB | capstone.CS_MODE_MCLASS)
    [insn] = md.disasm(image.word(pool).to_bytes(4, "little"), pool)
    assert insn.mnemonic == "bl"                    # what a code-only reading would have found
    assert thumb.scan(image, caller).calls == [fn(image, "helper_b").addr]


def test_a_branch_out_of_the_function_is_an_edge(image):
    # @test REQ-SB-012 : b to another function is an edge (counted as a call: the frame isn't proven popped)
    s = thumb.scan(image, fn(image, "asm_tail"))
    assert s.calls == [fn(image, "asm_leaf").addr] and s.sites == [] and s.errors == []


def test_a_function_with_size_zero_runs_to_the_next_function(image):
    # @test REQ-SB-012 : assembly with no .size (newlib's _start) is read up to the next function
    f = fn(image, "asm_nosize")
    assert f.size == 0
    s = thumb.scan(image, f)
    assert s.calls == [fn(image, "asm_leaf").addr] and s.errors == []


def test_returns_are_not_sites(image):
    # @test REQ-SB-012 : pop {..., pc} and bx lr return; they are neither edges nor sites
    s = thumb.scan(image, fn(image, "asm_leaf"))
    assert (s.calls, s.sites, s.errors) == ([], [], [])


def test_a_function_without_mapping_symbols_is_an_error(image):
    # @test REQ-SB-012 : no $t/$d marks means code can't be told from data: an error, never a guess
    bare = elfread.Image(path=Path("x.elf"), sha256="", compiler="", loaded=image.loaded)
    s = thumb.scan(bare, fn(image, "asm_caller"))
    assert s.errors and "no mapping symbols" in s.errors[0]


def write(tmp_path, text):
    p = tmp_path / "stack_bound.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_the_walk_goes_through_assembly_into_c(tmp_path, capsys):
    # @test REQ-SB-012 : a path through an assembly function reaches the C it calls
    text = BASE + '\n[[task]]\nentry = "asm_caller"\nstack_bytes = 1024\n' + ASM_FRAMES + \
        '\n[[indirect]]\nfunction = "asm_caller"\ntargets = []\nreason = "test: r3 holds data, never called"\n'
    rc = main([str(OUT / "corpus.elf"), "--su", str(OUT), "--project", str(write(tmp_path, text))])
    out = capsys.readouterr().out
    assert rc == 1                                  # task_b still fails
    path = out.split("worst path, task asm_caller")[1].split("\n\n")[0]
    assert "asm_caller 8 B" in path and "-> helper_b" in path


def test_an_unbound_site_in_assembly_is_an_error(tmp_path, capsys):
    # @test REQ-SB-012 : a blx rN in assembly needs an [[indirect]] entry like any other site
    text = BASE + '\n[[task]]\nentry = "asm_caller"\nstack_bytes = 1024\n' + ASM_FRAMES
    rc = main([str(OUT / "corpus.elf"), "--su", str(OUT), "--project", str(write(tmp_path, text))])
    assert rc == 2 and "asm_caller: indirect call at 0x" in capsys.readouterr().err


def graph(tmp_path):
    """A fresh image (attach_frames changes it) and its call graph."""
    image = elfread.load(OUT / "corpus.elf")
    proj = project.load(write(tmp_path, BASE + ASM_FRAMES))
    w = gcc.load_dir(OUT)
    analyze.attach_frames(image, w, proj)
    return image, analyze.build_graph(image, w, proj)


def test_a_call_the_compiler_doesnt_report_is_added_from_the_binary(tmp_path):
    # @test REQ-SB-012 : C made of inline assembly (or a libgcc call GCC emits itself) has a call the
    # .ci doesn't list; the disassembly adds it, so the walk can't stop short
    image, g = graph(tmp_path)
    f = fn(image, "inline_asm_caller")
    assert f.frame_source.startswith("gcc") and f.addr not in g.calls      # the compiler saw nothing
    assert analyze.binary_edges(image, g, f) == []
    assert (fn(image, "helper_b").addr, "call: binary") in g.calls[f.addr]


def test_compiler_edges_are_not_duplicated_by_the_binary(tmp_path):
    # @test REQ-SB-012 : an edge both witnesses see is one edge, from the compiler
    image, g = graph(tmp_path)
    f = fn(image, "task_a")
    before = list(g.calls[f.addr])
    analyze.binary_edges(image, g, f)
    assert g.calls[f.addr] == before                                       # verify, helper, helper_b


def test_a_compiler_site_is_not_reported_twice(tmp_path):
    # @test REQ-SB-012 : where the compiler reports an indirect site, the binary's copy isn't added
    image, g = graph(tmp_path)
    f = fn(image, "verify")
    before = list(g.sites[f.addr])
    analyze.binary_edges(image, g, f)
    assert g.sites[f.addr] == before
