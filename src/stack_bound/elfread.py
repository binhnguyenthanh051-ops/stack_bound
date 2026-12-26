"""Read the linked ELF: the function inventory, DWARF declaration sites, and the address-taken set.

The ELF is the referee (ADR-0001 D1): every function comes from its symbol table, keyed by address.
"""
from __future__ import annotations

import hashlib
from stack_bound.paths import base as path_base
import struct
from dataclasses import dataclass, field
from pathlib import Path

from elftools.elf.elffile import ELFFile
from elftools.elf.sections import SymbolTableSection

from stack_bound.errors import AnalysisError


@dataclass
class Function:
    addr: int                   # Thumb bit cleared
    size: int
    name: str
    is_global: bool
    decl: tuple[str, int, int] | None = None     # (file basename, line, column) from DWARF
    unit: str | None = None                       # basename of the compile unit it was emitted in
    frame: int | None = None                      # bytes, from a witness or an annotation
    frame_source: str = ""
    aliases: list[str] = field(default_factory=list)  # other STT_FUNC names at this address


@dataclass
class Image:
    path: Path
    sha256: str
    compiler: str
    functions: dict[int, Function] = field(default_factory=dict)      # addr -> function
    objects: dict[str, list[tuple[str | None, int]]] = field(default_factory=dict)  # name -> [(file, size)]
    address_taken: set[int] = field(default_factory=set)
    not_linked: list[str] = field(default_factory=list)              # compiler entries the linker removed
    not_linked_edges: int = 0                                         # call-graph edges out of them
    symbols: dict[str, set[int]] = field(default_factory=dict)        # name -> values (any defined symbol)
    loaded: list[tuple[int, bytes]] = field(default_factory=list)     # (address, contents) of loaded sections
    mapping: list[tuple[int, str]] = field(default_factory=list)      # sorted ARM mapping symbols: (addr, "t"|"d"|"a")

    def symbol(self, name: str) -> int:
        """Value of a symbol defined once (linker symbols included), or an error naming it."""
        values = self.symbols.get(name, set())
        if len(values) == 1:
            return next(iter(values))
        if not values:
            raise AnalysisError(f"symbol '{name}' not in the ELF")
        raise AnalysisError(f"symbol '{name}' has {len(values)} values in the ELF")

    def word(self, addr: int) -> int:
        """The 32-bit little-endian word the image holds at addr, from its loaded sections."""
        for start, raw in self.loaded:
            if start <= addr and addr + 4 <= start + len(raw):
                return struct.unpack_from("<I", raw, addr - start)[0]
        raise AnalysisError(f"address 0x{addr:08x} is not in any loaded section of the ELF")

    def by_name(self, name: str) -> list[Function]:
        return [f for f in self.functions.values() if f.name == name or name in f.aliases]

    def by_decl(self, base: str, line: int, col: int, name: str) -> list[Function]:
        return [f for f in self.functions.values()
                if f.decl == (base, line, col) and (f.name == name or name in f.aliases)]

    def object_size(self, spec: str) -> int:
        """Size of a data object, by 'name' or, for a static that isn't unique, 'file.c:name'."""
        # @impl REQ-SB-207 : a stack symbol that matches more than one object is an error, never a guess
        file, _, name = spec.rpartition(":")
        found = [(f, n) for f, n in self.objects.get(name, []) if not file or f == file]
        if len(found) == 1:
            return found[0][1]
        if not found:
            raise AnalysisError(f"stack symbol '{spec}' not in the ELF")
        where = ", ".join(sorted(f or "(global)" for f, _ in found))
        raise AnalysisError(f"stack symbol '{spec}' matches {len(found)} objects ({where}); "
                            f"write it as 'file.c:{name}'")


def load(path: Path) -> Image:
    """Load an unstripped ELF with DWARF, or refuse with what is missing."""
    # @impl REQ-SB-001 : refuse an ELF with no symbol table or no DWARF, naming what is missing
    # @impl REQ-SB-002 : every STT_FUNC symbol is in the inventory
    # (part of REQ-SB-003: functions keyed by address, Thumb bit cleared)
    data = path.read_bytes()
    with path.open("rb") as fh:
        elf = ELFFile(fh)
        symtab = elf.get_section_by_name(".symtab")
        missing = []
        if not isinstance(symtab, SymbolTableSection):
            missing.append("no symbol table (.symtab): the ELF is stripped")
        if not elf.has_dwarf_info() or elf.get_section_by_name(".debug_info") is None:
            missing.append("no DWARF (.debug_info): build with -g")
        if missing:
            raise AnalysisError([f"{path.name}: {m}" for m in missing])

        image = Image(path=path, sha256=hashlib.sha256(data).hexdigest(), compiler=_compiler(elf))
        file = None                                 # local symbols follow their STT_FILE symbol
        for sym in symtab.iter_symbols():
            kind = sym["st_info"]["type"]
            if kind == "STT_FILE":
                file = path_base(sym.name) if sym.name else None
                continue
            if sym["st_shndx"] == "SHN_UNDEF" or not sym.name:
                continue
            if sym.name[:2] in ("$t", "$d", "$a") and sym.name[2:3] in ("", "."):
                # ARM mapping symbols (AAELF32 5.5.5): where code ($t Thumb, $a Arm) and data ($d) start
                image.mapping.append((sym["st_value"], sym.name[1]))
                continue
            if kind != "STT_SECTION":
                image.symbols.setdefault(sym.name, set()).add(sym["st_value"])
            if kind == "STT_FUNC":
                addr = sym["st_value"] & ~1
                fn = image.functions.get(addr)
                if fn is None:
                    image.functions[addr] = Function(
                        addr=addr, size=sym["st_size"], name=sym.name,
                        is_global=sym["st_info"]["bind"] in ("STB_GLOBAL", "STB_WEAK"))
                elif sym.name != fn.name and sym.name not in fn.aliases:
                    fn.aliases.append(sym.name)     # e.g. newlib's _start = _mainCRTStartup
            elif kind == "STT_OBJECT":
                local = sym["st_info"]["bind"] == "STB_LOCAL"
                image.objects.setdefault(sym.name, []).append((file if local else None, sym["st_size"]))
        _attach_decls(elf, image)
        image.mapping.sort()
        image.loaded = [(sec["sh_addr"], sec.data()) for sec in elf.iter_sections()
                        if sec["sh_type"] == "SHT_PROGBITS" and sec["sh_flags"] & 0x2]     # SHF_ALLOC
        image.address_taken = _address_taken(elf, image)
    return image


def _compiler(elf: ELFFile) -> str:
    sec = elf.get_section_by_name(".comment")
    if sec is None:
        return "unknown"
    text = sec.data().split(b"\x00")
    return next((t.decode("ascii", "replace") for t in text if t.startswith(b"GCC")), "unknown")


def _attach_decls(elf: ELFFile, image: Image) -> None:
    """Give every function its DWARF declaration site, the join key for compiler data."""
    dwarf = elf.get_dwarf_info()
    for cu in dwarf.iter_CUs():
        lineprog = dwarf.line_program_for_CU(cu)
        files = _file_table(lineprog)
        top = cu.get_top_DIE().attributes.get("DW_AT_name")
        unit = path_base(top.value.decode() if isinstance(top.value, bytes) else str(top.value)) if top else None
        for die in cu.iter_DIEs():
            if die.tag != "DW_TAG_subprogram" or "DW_AT_low_pc" not in die.attributes:
                continue
            addr = die.attributes["DW_AT_low_pc"].value & ~1
            fn = image.functions.get(addr)
            if fn is None:
                continue
            name = _die_name(die)
            if name is not None and name != fn.name and name not in fn.aliases:
                # A function --gc-sections removed keeps its DWARF with low_pc 0 (Node B: 335 of them);
                # where a live function sits at 0 (CM7 ITCM) it must not take that function's place.
                # (part of REQ-SB-003: a DWARF entry joins only the function of its own name)
                continue
            fn.unit = unit                  # a header's static inline is emitted in its includer's unit
            if "DW_AT_decl_line" not in die.attributes:
                continue
            fidx = die.attributes.get("DW_AT_decl_file")
            fname = files.get(fidx.value, "") if fidx is not None else ""
            col = die.attributes["DW_AT_decl_column"].value if "DW_AT_decl_column" in die.attributes else 0
            fn.decl = (path_base(fname), die.attributes["DW_AT_decl_line"].value, col)


def _die_name(die) -> str | None:
    """A subprogram's name, following DW_AT_abstract_origin / DW_AT_specification (out-of-line copies)."""
    for _ in range(4):
        if "DW_AT_name" in die.attributes:
            v = die.attributes["DW_AT_name"].value
            return v.decode() if isinstance(v, bytes) else str(v)
        ref = next((a for a in ("DW_AT_abstract_origin", "DW_AT_specification") if a in die.attributes), None)
        if ref is None:
            return None
        die = die.get_DIE_from_attribute(ref)
    return None


def _file_table(lineprog) -> dict[int, str]:
    if lineprog is None:
        return {}
    entries = lineprog["file_entry"]
    version = lineprog["version"]
    base = 0 if version >= 5 else 1             # DWARF 5 file indices start at 0
    out = {}
    for i, e in enumerate(entries):
        name = e.name.decode() if isinstance(e.name, bytes) else str(e.name)
        out[i + base] = name
    return out


def _address_taken(elf: ELFFile, image: Image) -> set[int]:
    """Functions whose address (Thumb bit set) appears as an aligned word in any loaded section.

    Covers const tables (.rodata), initialised data (.data) and literal pools in code.
    """
    # (part of REQ-SB-104: data words and literal pools; movw/movt and adr come with the binary witness)
    starts = set(image.functions)
    taken: set[int] = set()
    for sec in elf.iter_sections():
        if sec["sh_type"] != "SHT_PROGBITS" or not (sec["sh_flags"] & 0x2):     # SHF_ALLOC
            continue
        raw = sec.data()
        for off in range(0, len(raw) - 3, 4):
            (word,) = struct.unpack_from("<I", raw, off)
            if word & 1 and (word & ~1) in starts:
                taken.add(word & ~1)
    return taken
