# Protocol emulator core: v1 ISA and host interface

## Overview

One programmable lane drives 8 GPIO pins (`uio[7:0]`). A host (the RP2350 on the demo board) loads a program of up to 32 16-bit instructions over a small SPI port, writes configuration registers, and talks to the program through two 4-entry 16-bit FIFOs.

The core executes one instruction per tick. A tick is every `CLKDIV` clock cycles (0 or 1 = every cycle). Inputs pass through a 2-flop synchronizer before the core sees them.

## Pins

| Pin | Use |
|---|---|
| `ui[0]` | Host SPI CS_n |
| `ui[1]` | Host SPI SCK (mode 0, keep below clk/8) |
| `ui[2]` | Host SPI MOSI |
| `uo[7]` | Host SPI MISO |
| `uo[6:0]` | Mirror of GPIO outputs 6..0 (always driven) |
| `uio[7:0]` | GPIO 7..0: lane pins, direction set by the program |

## Instruction format

```
15  13 12      8 7            0
[ op ] [ delay/side ] [ argument ]
```

The 5-bit delay/side field holds `side_n` side-set bits (top) and the rest as delay. After an instruction completes, the core idles for `delay` ticks. Side-set values are driven every tick the instruction is current, including while it stalls.

| op | Mnemonic | Argument | Behavior |
|---|---|---|---|
| 0 | `jmp cond, addr` | `[7:5]` cond, `[4:0]` addr | Jump if cond: always, `!x`, `x--`, `!y`, `y--`, `pin` (`jmp_pin`), `!osre`, `x!=y`. `x--`/`y--` test non-zero, then decrement. |
| 1 | `wait pol pin n` | `[7]` pol, `[2:0]` pin | Stall until GPIO n equals pol. |
| 2 | `in src, bits` | `[7:5]` src, `[4:0]` bits | Shift bits from pins (at `in_base`), x, y, null, isr, osr into ISR. Autopush at `push_th`. |
| 3 | `out dst, bits` | `[7:5]` dst, `[4:0]` bits | Shift bits out of OSR to pins (`out_base`, `out_count`), x, y, null, pindirs, pc. Autopull at `pull_th`. |
| 4 | `push`/`pull [block|noblock]` | `[7]` pull, `[6]` block | Push ISR to RX FIFO and clear it, or pull TX FIFO into OSR. Non-blocking pull of an empty FIFO copies X. |
| 5 | `mov dst, [op]src` | `[7:5]` dst, `[4:3]` op, `[2:0]` src | Copy with optional invert (`!`) or bit-reverse (`::`). dst: pins, x, y, isr, osr, pindirs, pc. src: pins, x, y, isr, osr, null. |
| 6 | `set dst, imm` | `[7:5]` dst, `[4:0]` imm | Write a 5-bit value to pins (`set_base`, `set_count`), x, y, pindirs. |
| 7 | `nop` | | Nothing (useful with side-set and delay). |

`.wrap_target` and `.wrap` set where execution loops back to without a `jmp`.

## Configuration registers

| # | Name | Fields |
|---|---|---|
| 0 | CLKDIV | Ticks every N cycles (0/1 = every cycle) |
| 1 | PINCTRL | `[2:0]` out_base, `[5:3]` set_base, `[8:6]` in_base, `[11:9]` side_base, `[13:12]` side_n |
| 2 | EXECCTRL | `[2:0]` jmp_pin, `[7:3]` wrap_top, `[12:8]` wrap_bottom (reset: wrap_top = 31) |
| 3 | SHIFTCTRL | `[0]` out shift right, `[1]` in shift right, `[2]` autopull, `[3]` autopush, `[8:4]` pull_th, `[13:9]` push_th (0 = 16) |
| 4 | PINCTRL2 | `[3:0]` out_count, `[7:4]` set_count |

Pin groups wrap around modulo 8.

## Host SPI commands

One command per CS_n frame, MSB first. Read data always comes back in bytes 3 and 4 (0-indexed) of the frame.

| Frame | Effect |
|---|---|
| `10 addr hi lo` | Write instruction memory |
| `20 reg hi lo` | Write config register |
| `30` / `31` / `32` | Run / halt / restart (reset PC, registers, pins, FIFOs) |
| `40 hi lo` | Push word into TX FIFO (dropped if full) |
| `50 xx xx HI LO` | Pop RX FIFO (0 if empty) |
| `60 xx xx ST xx` | Status: `[0]` tx empty, `[1]` tx full, `[2]` rx empty, `[3]` rx full, `[4]` running |
| `70 addr hi lo` | Write SRAM word |
| `71 addr xx HI LO` | Read SRAM word |

## Assembler

```
python3 tools/peasm.py firmware/uart_tx.pe
```

prints one hex word per line. `tools/peasm.py` also exposes `assemble(text)` for scripts and tests.
