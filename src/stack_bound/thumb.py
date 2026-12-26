"""Thumb-2 call edges from the disassembly, for functions the compiler witness doesn't cover.

Assembly, libgcc and the C library are linked without .su/.ci files, so the compiler witness has no
edges out of them, and a walk would stop there without a word: Node A's assembly Reset_Handler calls
main() (ADR-0001 addendum §11). This decodes such a function and classifies every write to pc
(ADR-0001 D5, Table 3):

  bl <f>                       call edge
  b <outside the function>     edge, counted as a call (the frame isn't proven popped: an over-estimate)
  blx rN / bx rN (not lr)      indirect site, needs an [[indirect]] entry
  bx lr, pop {..., pc}         return
  ldr pc, [sp], #4             return
  any other write to pc        indirect site

Only code regions are decoded: the ARM mapping symbols ($t, $a code; $d data; AAELF32 5.5.5) mark
literal pools, which would otherwise decode as instructions (a data word can look like a bl). This is
not the binary witness of D2: it gives no frames, and it never runs on a function the compiler covers.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field

import capstone
from capstone import arm_const as A

from stack_bound.elfread import Function, Image

_MD = capstone.Cs(capstone.CS_ARCH_ARM, capstone.CS_MODE_THUMB | capstone.CS_MODE_MCLASS)
_MD.detail = True


@dataclass
class Scan:
    calls: list[int] = field(default_factory=list)       # function addresses, in program order, no repeats
    sites: list[str] = field(default_factory=list)       # "0x10000a6 blx r3"
    errors: list[str] = field(default_factory=list)


def extent(image: Image, fn: Function) -> int:
    """End address of fn. Assembly with no .size (newlib's crt0 _start) has size 0 in the ELF: it
    runs to the next function, or to the end of its section, as a disassembler reads it."""
    if fn.size:
        return fn.addr + fn.size
    later = [a for a in image.functions if a > fn.addr]
    section_end = next((b + len(r) for b, r in image.loaded if b <= fn.addr < b + len(r)), fn.addr)
    return min(later + [section_end])


def _code_ranges(image: Image, fn: Function) -> list[tuple[int, int]] | None:
    """[start, end) pieces of fn that the mapping symbols mark as code; None if there are no marks."""
    if not image.mapping:
        return None
    addrs = [a for a, _ in image.mapping]
    end = extent(image, fn)
    i = bisect_right(addrs, fn.addr) - 1
    kind = image.mapping[i][1] if i >= 0 else None
    if kind is None:
        return None
    cuts = [(fn.addr, kind)] + [(a, k) for a, k in image.mapping[i + 1:] if a < end]
    ranges = []
    for n, (start, k) in enumerate(cuts):
        stop = cuts[n + 1][0] if n + 1 < len(cuts) else end
        if k in ("t", "a") and stop > start:
            if ranges and ranges[-1][1] == start:
                ranges[-1] = (ranges[-1][0], stop)
            else:
                ranges.append((start, stop))
    return ranges


def _bytes(image: Image, start: int, stop: int) -> bytes | None:
    for base, raw in image.loaded:
        if base <= start and stop <= base + len(raw):
            return raw[start - base:stop - base]
    return None


def _is_return(insn) -> bool:
    ops = insn.operands
    if insn.id == A.ARM_INS_BX:
        return ops[0].type == A.ARM_OP_REG and ops[0].reg == A.ARM_REG_LR
    if insn.id == A.ARM_INS_POP:
        return True                       # pc comes back from the stack
    if insn.id == A.ARM_INS_LDM:          # ldm sp!, {..., pc} is a pop; ldm rN, {..., pc} is a jump
        return ops[0].type == A.ARM_OP_REG and ops[0].reg == A.ARM_REG_SP
    if insn.id == A.ARM_INS_LDR and len(ops) >= 2 and ops[1].type == A.ARM_OP_MEM:
        return ops[1].mem.base == A.ARM_REG_SP and insn.writeback
    return False


def scan(image: Image, fn: Function) -> Scan:
    """Edges and indirect sites of one function, from its code bytes."""
    # @impl REQ-SB-012 : direct calls and branches out of a function with no compiler data, from its
    # code regions only; an indirect branch is a site; an undecodable instruction is an error
    out = Scan()
    ranges = _code_ranges(image, fn)
    if ranges is None:
        out.errors.append(f"{fn.name}: no mapping symbols ($t/$d) for it, so code can't be told from data")
        return out
    lo, hi = fn.addr, extent(image, fn)
    for start, stop in ranges:
        if any(k == "a" for a, k in image.mapping if start <= a < stop):
            out.errors.append(f"{fn.name}: Arm (not Thumb) code at 0x{start:08x}")
            continue
        raw = _bytes(image, start, stop)
        if raw is None:
            out.errors.append(f"{fn.name}: 0x{start:08x}..0x{stop:08x} is not in a loaded section")
            continue
        pos = start
        for insn in _MD.disasm(raw, start):
            pos = insn.address + insn.size
            ops = insn.operands
            if insn.id in (A.ARM_INS_BL, A.ARM_INS_B, A.ARM_INS_BLX) and ops and ops[0].type == A.ARM_OP_IMM:
                target = ops[0].imm
                if insn.id == A.ARM_INS_B and lo <= target < hi:
                    continue                                        # a branch inside the function
                if insn.id == A.ARM_INS_BLX:
                    out.errors.append(f"{fn.name}: 0x{insn.address:08x} blx to Arm state")
                    continue
                callee = image.functions.get(target & ~1)
                if callee is None:
                    out.errors.append(f"{fn.name}: 0x{insn.address:08x} {insn.mnemonic} {insn.op_str} "
                                      "goes to an address that is not a function")
                elif callee.addr not in out.calls:
                    out.calls.append(callee.addr)
                continue
            if insn.id in (A.ARM_INS_CBZ, A.ARM_INS_CBNZ, A.ARM_INS_TBB, A.ARM_INS_TBH):
                if insn.id in (A.ARM_INS_CBZ, A.ARM_INS_CBNZ) and not lo <= ops[1].imm < hi:
                    out.errors.append(f"{fn.name}: 0x{insn.address:08x} {insn.mnemonic} leaves the function")
                continue                                            # tbb/tbh: a switch inside the function
            if insn.id in (A.ARM_INS_BLX, A.ARM_INS_BX):             # register operand (imm handled above)
                if not _is_return(insn):
                    out.sites.append(f"0x{insn.address:08x} {insn.mnemonic} {insn.op_str}")
                continue
            _, written = insn.regs_access()
            if A.ARM_REG_PC in written and not _is_return(insn):
                out.sites.append(f"0x{insn.address:08x} {insn.mnemonic} {insn.op_str}")
        if pos != stop:
            out.errors.append(f"{fn.name}: can't decode the instruction at 0x{pos:08x}")
    return out
