/* Compiled with -ffunction-sections: --gc-sections removes dropped_fn, but its DWARF entry stays
 * (kept_fn keeps the unit's DWARF alive), with DW_AT_low_pc relocated to 0. The corpus links .text
 * at 0 (like Node B's CM7 ITCM), so a function really lives at 0 too. The tool must not mistake one
 * for the other (Node B: body_msgs.c's dropped inline vs CM7_CpuIntr0_Handler, 2026-11-18). */
int dropped_fn(int x)
{
    return x * 3;
}

int kept_fn(int x)
{
    return x + 7;
}
