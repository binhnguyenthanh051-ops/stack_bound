/* Test corpus for the main stack (REQ-SB-204..206). Built by tests/corpus/build.sh, which also
 * defines the linker symbols a real linker script would: __StackTop, __StackLimit (a 2 KB main
 * stack) and __Vectors_End (the end of the 20-word table below).
 *
 * What each piece exercises:
 *   - the reset path: Reset_Handler -> main -> clock_init / isr_register / start_scheduler.
 *     main takes the task entries as data (like xTaskCreate), so no task is on this path.
 *   - the vector table: fixed-priority exceptions (NMI, HardFault), the RTOS handlers, three
 *     peripheral IRQs, and Default_Handler in several slots (one function, counted once).
 *   - a runtime registration: can_rx_isr is written into a RAM table by isr_register, so only an
 *     [[isr]] entry in the project file can tell the tool it runs on the main stack. */
#include <stdint.h>

typedef void (*vec_t)(void);
typedef void (*task_fn)(void *);

extern uint32_t __StackTop;                 /* linker symbol (build.sh) */
extern const task_fn g_tasks[];             /* tasks.c */
extern volatile uint32_t g_sink;            /* tasks.c */

void Reset_Handler(void);
void NMI_Handler(void);
void HardFault_Handler(void);
void SVC_Handler(void);
void PendSV_Handler(void);
void SysTick_Handler(void);
void Default_Handler(void);
void can_irq(void);
void timer_irq(void);
void uart_irq(void);
void can_rx_isr(void);
void board_hook(void);

/* Work with a frame proportional to n words, so each handler has a distinct, visible depth. */
#define WORK(n)                                                         \
    do {                                                                \
        volatile uint32_t buf_[(n)];                                    \
        for (uint32_t i_ = 0u; i_ < (uint32_t)(n); i_++) { buf_[i_] = g_sink + i_; } \
        g_sink = buf_[g_sink % (uint32_t)(n)];                          \
    } while (0)

static __attribute__((noinline)) void can_copy(void) { WORK(40); }    /* below can_irq */

void NMI_Handler(void)       { WORK(2); }
void HardFault_Handler(void) { for (;;) { g_sink++; } }
void SVC_Handler(void)       { WORK(4); }
void PendSV_Handler(void)    { WORK(12); }
void SysTick_Handler(void)   { WORK(6); }
void Default_Handler(void)   { for (;;) { } }
void can_irq(void)           { WORK(8); can_copy(); }
void timer_irq(void)         { WORK(24); }
void uart_irq(void)          { WORK(16); }
void can_rx_isr(void)        { WORK(20); }

__attribute__((section(".vectors"))) const vec_t __Vectors[20] = {
    (vec_t)&__StackTop,     /*  0 initial SP */
    Reset_Handler,          /*  1 */
    NMI_Handler,            /*  2 */
    HardFault_Handler,      /*  3 */
    Default_Handler,        /*  4 MemManage */
    Default_Handler,        /*  5 BusFault */
    Default_Handler,        /*  6 UsageFault */
    0, 0, 0, 0,             /*  7-10 reserved */
    SVC_Handler,            /* 11 */
    Default_Handler,        /* 12 DebugMon */
    0,                      /* 13 reserved */
    PendSV_Handler,         /* 14 */
    SysTick_Handler,        /* 15 */
    can_irq,                /* 16 IRQ0 */
    timer_irq,              /* 17 IRQ1 */
    uart_irq,               /* 18 IRQ2 */
    Default_Handler,        /* 19 IRQ3: can_rx_isr is registered here at runtime */
};

vec_t s_ram_vectors[20];
task_fn g_created[4];

static __attribute__((noinline)) void clock_init(void) { WORK(30); }

static __attribute__((noinline)) void isr_register(uint32_t irq, vec_t fn)
{
    s_ram_vectors[16u + irq] = fn;
}

static __attribute__((noinline, noreturn)) void start_scheduler(void)
{
    for (;;) { g_sink++; }
}

int main(void)
{
    clock_init();
    board_hook();                           /* weak here, overridden by util.c */
    isr_register(3u, can_rx_isr);
    for (uint32_t i = 0u; i < 4u; i++) { g_created[i] = g_tasks[i]; }    /* data, not calls */
    start_scheduler();
}

void Reset_Handler(void)
{
    g_sink = (uint32_t)(uintptr_t)__Vectors;     /* VTOR; also keeps the table linked */
    (void)main();
}

/* C whose body is inline assembly (like startup_cm7.c's Default_Fault_Handler): GCC reports a frame
 * of 0 and no calls, but it calls helper_b. Only the disassembly sees that. */
extern int helper_b(int x);
void inline_asm_caller(void)
{
    __asm volatile ("push {lr}\n\tbl helper_b\n\tpop {lr}" ::: "r0", "r1", "r2", "r3", "memory");
}

/* A weak default that util.c overrides, like startup_cm7.c's cy_toolchain_init: GCC's .ci names it
 * "isr.c:board_hook", but the linked one is util.c's global. */
__attribute__((weak)) void board_hook(void)
{
}
