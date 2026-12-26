/* Assembly: GCC writes no .su or .ci for it, so frames come from annotations and calls from the
 * disassembly (ADR-0001 addendum §11). */
    .syntax unified
    .thumb
    .text

/* A leaf. */
    .global asm_leaf
    .type asm_leaf, %function
asm_leaf:
    push {r4, r5, lr}
    movs r4, #0
    pop  {r4, r5, pc}
    .size asm_leaf, .-asm_leaf

/* A second name for asm_leaf (like newlib's _start = _mainCRTStartup). */
    .global asm_alias
    .type asm_alias, %function
    .thumb_set asm_alias, asm_leaf

/* A caller: a direct call to C, an indirect call, and a literal word that decodes as a bl if
 * the disassembler reads data as code (the $d mapping symbol says it is data). */
    .global asm_caller
    .type asm_caller, %function
asm_caller:
    push {r4, lr}
    bl   helper_b
    ldr  r3, 1f
    blx  r3
    pop  {r4, pc}
    .align 2
1:  .word 0xf800f000
    .size asm_caller, .-asm_caller

/* No .size, like newlib's crt0 _start: the ELF says 0 bytes. It runs to the next function. */
    .global asm_nosize
    .type asm_nosize, %function
asm_nosize:
    push {r4, lr}
    bl   asm_leaf
    pop  {r4, pc}

/* A branch out of the function: counted as a call (its frame isn't proven popped). */
    .global asm_tail
    .type asm_tail, %function
asm_tail:
    push {r4, lr}
    pop  {r4, lr}
    b.w  asm_leaf
    .size asm_tail, .-asm_tail
