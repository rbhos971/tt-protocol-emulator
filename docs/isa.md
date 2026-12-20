# Protocol emulator: v6 ISA and host interface

## Overview

Four independent programmable lanes share 8 GPIO pins (`uio[7:0]`). Each lane has its own 256 x 16-bit program SRAM, configuration registers, CRC unit, line coder and two 8-entry 16-bit FIFOs. A host (the RP2350 on the demo board) loads programs, writes configuration registers and exchanges data with every lane over one small SPI port.

All lanes read the same synchronized GPIO inputs. When several lanes drive the same pin, the lowest-numbered lane with that pin's direction set to output wins.

The core has a two-stage fetch: the instruction that executes comes from a register, and the SRAM reads the one after it at the same time, so the SRAM access time is not in the execute path. The fetch address follows the program flow (fall-through, wrap, or the jump target), and conditional jumps are decided on the state the jump will see, forwarded from the instruction in front of it. So every instruction, taken jumps included, still takes exactly one tick (plus its delay). Two exceptions: a computed jump (`out pc` or `mov pc`) costs one extra clock at CLKDIV 1 (none if CLKDIV is 2 or more, or the computed jump has a delay), and `jmp pin` samples the pin one clock before the jump executes. Several programs can sit in the SRAM at once, and the host can start any of them by address. While the core runs it owns the SRAM; the host can read and write it only while the core is halted.

The core executes one instruction per tick. A tick is every `CLKDIV` clock cycles (0 or 1 = every cycle). Inputs pass through a 2-flop synchronizer before the core sees them.

## Pins

| Pin | Use |
|---|---|
| `ui[0]` | Host SPI CS_n |
| `ui[1]` | Host SPI SCK (mode 0, keep below clk/8) |
| `ui[2]` | Host SPI MOSI |
| `ui[6:3]` | Fast port nibble in (push mode) |
| `ui[7]` | Fast port strobe: every toggle moves one nibble |
| `uo[7]` | Host SPI MISO |
| `uo[6:0]` | Mirror of GPIO outputs 6..0; while the fast port is on, `uo[3:0]` is its nibble out (pop mode) and `uo[4]` its flag |
| `uio[7:0]` | GPIO 7..0: lane pins, direction set by the program |

## Instruction format

```
15  13 12      8 7            0
[ op ] [ delay/side ] [ argument ]
```

The 5-bit delay/side field holds `side_n` side-set bits (top) and the rest as delay. `jmp` needs 8 bits for its target, so it has only a 2-bit delay/side field:

```
15  13 12 11 10   8 7        0
[000 ] [d/s] [cond] [ target ]
```

With `.side_set 0` that gives `jmp` a delay of 0-3, with `.side_set 1` one side bit and a delay of 0-1, and with `.side_set 2` two side bits and no delay. After an instruction completes, the core idles for `delay` ticks. Side-set values are driven every tick the instruction is current, including while it stalls.

| op | Mnemonic | Argument | Behavior |
|---|---|---|---|
| 0 | `jmp cond, addr` | `[10:8]` cond, `[7:0]` addr | Jump if cond: always, `!x`, `x--`, `!y`, `y--`, `pin` (`jmp_pin`), `!osre`, `x!=y`. `!osre` means the OSR still holds unshifted bits; with autopull on it also counts words waiting in the TX FIFO and a pending stuff bit, so it reads as "more to send". `x--`/`y--` test non-zero, then decrement. |
| 1 | `wait pol pin n` / `wait pol irq n` | `[7]` pol, `[6:5]` source (0 pin, 1 irq), `[2:0]` index | Stall until pin `in_base + n` (relative, so programs can be moved to other pins) or shared flag `n` equals pol. `wait 1 irq n` clears the flag when it fires, so the flag is a token; lanes waiting on the same flag all fire in the same clock. Each lane sees the flags through a local register (for timing), so another lane's change shows up 2 clocks later; a lane never sees a flag it has just consumed or cleared. Use one consumer per token flag. |
| 2 | `in src, bits` | `[7:5]` src, `[4:0]` bits | Shift bits from pins (at `in_base`), x, y, null, isr, osr into ISR. Autopush at `push_th`. |
| 3 | `out dst, bits` | `[7:5]` dst, `[4:0]` bits | Shift bits out of OSR to pins (`out_base`, `out_count`), x, y, null, pindirs, pc. Autopull at `pull_th`. |
| 4 | `push`/`pull [block|noblock]` | `[7]` pull, `[6]` block | Push ISR to RX FIFO and clear it, or pull TX FIFO into OSR. Non-blocking pull of an empty FIFO copies X. |
| 5 | `mov dst, [op]src` | `[7:5]` dst, `[4:3]` op, `[2:0]` src | Copy with optional invert (`!`) or bit-reverse (`::`). dst: pins, x, y, isr, osr, pindirs, pc, crc. src: pins, x, y, isr, osr, null, crc (high half), crclo (low half of a 32-bit CRC, op `[4:3]` = 3), status (`[0]` stuff error, `[1]` end of frame (Manchester) or end of packet (SE0), `[2]` bus monitor mismatch). |
| 6 | `set dst, imm` | `[7:5]` dst, `[4:0]` imm | Write a 5-bit value to pins (`set_base`, `set_count`), x, y, pindirs, or coder (reset the line coder and decoders: NRZI level = `imm[0]`, stuff counters cleared, the clock-recovery decoder waits for the next edge; `imm[1]` also clears the error flags). |
| 7 | `irq set n` / `irq clear n` | `[6]` clear, `[2:0]` flag | Set or clear one of the 8 flags shared by all lanes and the host (`irq n` = `irq set n`). A flag set in one clock can release a waiting lane 2 clocks later (each hop of a token between two lanes costs 2 clocks). |

`nop` assembles to `mov y, y`.

### Operand encodings and exact semantics

| Field | Encoding |
|---|---|
| `in` source `[7:5]` | 0 pins, 1 x, 2 y, 3-5 null, 6 isr, 7 osr |
| `out` destination `[7:5]` | 0 pins, 1 x, 2 y, 3 null, 4 pindirs, 5 pc, 6-7 null |
| `mov` destination `[7:5]` | 0 pins, 1 x, 2 y, 3 isr, 4 osr, 5 pindirs, 6 pc, 7 crc |
| `mov` source `[2:0]` | 0 pins, 1 x, 2 y, 3 isr, 4 osr, 5 null, 6 crc, 7 status |
| `mov` op `[4:3]` | 0 none, 1 invert, 2 bit-reverse, 3 none (with source crc: the low half) |
| `set` destination `[7:5]` | 0 pins, 1 x, 2 y, 3 coder, 4 pindirs, 5-7 none |

- **Bit counts.** A count of 0 or more than 16 in `in`/`out` means 16. The shift counters saturate at 16.
- **Pins.** Reading pins gives bit k = pin `base + k` (mod 8) in bits 7:0, zeros above. Writing pins or pindirs puts bit k of the value on pin `base + k` for k below the count (out_count for `out` and `mov`, set_count for `set`). `set x`/`set y` zero-extend the 5-bit value.
- **Shifting.** `in` left: `isr = isr << n | data`; right: `isr = isr >> n | data << (16 - n)`. `out` right takes the low n bits (`osr >>= n`); left takes the top n bits (`osr <<= n`).
- **Autopush** happens in the same instruction as the `in` that brings the count to `push_th`: the pushed word includes the new bits, and the ISR and its count clear. If the RX FIFO is full the `in` stalls without shifting.
- **Autopull** happens at the start of an `out` that finds the OSR count at `pull_th`: the `out` shifts from the fresh FIFO word (its count restarts at n). With the TX FIFO empty the `out` stalls (unless an append is due).
- `mov isr, src` and `pull` set the respective count to 0 (ISR empty, OSR full); so does `mov osr, src`. `push` clears the ISR. A non-blocking `push` into a full RX FIFO clears the ISR and the word is lost.
- `jmp x--` / `jmp y--` decrement whether or not the jump is taken (0 wraps to 0xFFFF).
- Side-set is applied after the instruction's own pin write, so it wins on a pin both touch.
- `jmp !osre`, like `jmp pin`, is decided one clock before the `jmp` executes. A `jmp` fetched in that clock (CLKDIV 1 right after the previous instruction) also sees a word the host pushes in that clock; one that was already waiting (CLKDIV 2 or more, or after a delay or a stall) sees the TX FIFO as it was at the start of that clock, so a word pushed in exactly that clock is seen on the next pass. A firmware loop cannot tell this from the host being one clock later.

`.wrap_target` and `.wrap` set where execution loops back to without a `jmp`. `.origin N` places a program at SRAM address N, so several programs can be loaded side by side.

## Configuration registers

| # | Name | Fields |
|---|---|---|
| 0 | CLKDIV | Ticks every N cycles (0/1 = every cycle) |
| 1 | PINCTRL | `[2:0]` out_base, `[5:3]` set_base, `[8:6]` in_base, `[11:9]` side_base, `[13:12]` side_n |
| 2 | EXECCTRL | `[7:0]` wrap_top, `[15:8]` wrap_bottom (reset: wrap_top = 255, wrap_bottom = 0) |
| 3 | SHIFTCTRL | `[0]` out shift right, `[1]` in shift right, `[2]` autopull, `[3]` autopush, `[8:4]` pull_th, `[13:9]` push_th (0 = 16) |
| 4 | PINCTRL2 | `[3:0]` out_count, `[7:4]` set_count, `[10:8]` jmp_pin, `[11]` bus monitor, lanes 0 and 1 only (flag when a clock-recovery sample differs from the lane's own `out_base` pin, for CAN arbitration) |
| 5 | CRCPOLY | CRC polynomial, left-aligned (see below) |
| 6 | CRCSRC | `[1:0]` which bits feed the CRC: 0 none, 1 bits shifted by `out`, 2 bits shifted by `in`; `[2]` 32-bit CRC; `[3]` append the CRC on autopull; `[4]` invert the appended CRC; `[10:5]` appended length in bits |
| 8 | CRCPOLYLO | Low 16 bits of a 32-bit CRC polynomial (with CRCSRC `[2]`) |
| 7 | LINECTRL | `[0]` NRZI, `[1]` differential output (and, with clock recovery, SE0 detection on `in_base + 1`), `[3:2]` bit stuffing: 0 off, 1 USB, 2 CAN, `[4]` Manchester, `[9:5]` Manchester TX half-bit length or clock-recovery bit period, in ticks, `[14:10]` Manchester RX holdoff in clocks or clock-recovery sample point in ticks, `[15]` NRZ clock recovery for `in`, lanes 0 and 1 only |

Pin groups wrap around modulo 8.

## CRC unit

The lane has a 32-bit CRC register that updates as bits pass through the shift registers, so protocols can check or append a CRC with no help from the host. Every bit that `out` (CRCSRC = 1) or `in` (CRCSRC = 2) shifts updates it, in wire order: for a left shift the most significant of the shifted bits goes first, for a right shift the least significant. The CRC takes up to 8 bits per instruction (an `in` or `out` of more bits updates it with the first 8 in wire order); protocols feed it 1 or 8 bits at a time. This keeps the CRC logic small enough for 60 MHz with a 32-bit register.

Each bit `b` does `fb = crc[31] ^ b; crc = (crc << 1) ^ (fb ? POLY : 0)`, where POLY is `{CRCPOLY, CRCPOLYLO}` in 32-bit mode (CRCSRC `[2]`) and `{CRCPOLY, 0}` otherwise. So a CRC of up to 16 bits works exactly as on a 16-bit unit: write `poly << (16 - w)` to CRCPOLY and `init << (16 - w)` with `mov crc, src`, and read the result from the top `w` bits of `mov dst, crc`. In 32-bit mode, `mov crc, src` writes `src` to both halves (0 or all ones, the usual initial values), `mov dst, crc` reads the high half and `mov dst, crclo` the low half. The CRC update runs one clock after the shift that feeds it, so the long CRC logic never shares a clock cycle with the fetch; a read in the very next cycle waits one cycle for it. Reflected output and a final XOR (as in USB) are one `mov` with `::` or `~`.

**Append on autopull** (CRCSRC `[3]`). When autopull needs a word and the TX FIFO is empty, it takes the next chunk of the CRC instead of stalling, so the CRC follows the data on the wire with no gap and no instructions: the frame ends when the host stops pushing. The appended value is the CRC (inverted if CRCSRC `[4]`), sent highest coefficient first, so bit-reversed for a right shift; `[10:5]` bits go out in chunks of the autopull threshold. `jmp !osre` counts the chunks still to append, so the usual `out ...; jmp !osre` loop sends them. The append happens once per arming: `mov crc, src` (the CRC reset at the start of a frame) arms it, and a restart leaves it disarmed. For Ethernet: CRCSRC = out | 32-bit | append | invert | 32 << 5.

Tested against zlib's CRC-32 and the standard check values: CRC-16/CCITT-FALSE, CRC-15/CAN, CRC-5/USB and CRC-16/USB.

## Line coder

When LINECTRL is non-zero, every 1-bit `out pins, 1` and `in pins, 1` goes through the line coder. Wider shifts and other sources and destinations are not affected.

- **Bit stuffing.** USB mode inserts a 0 after six 1s; CAN mode inserts the opposite bit after five equal bits. When a stuff bit is due, `out` sends it without taking a bit from the OSR, and `in` drops it without shifting the ISR. With autopull/autopush (or `jmp !osre`) set to the frame width, byte boundaries take care of themselves and the bit timing of the loop does not change. A received stuff bit with the wrong value sets the sticky stuff error (host status bit 5, `mov dst, status`).
- **NRZI** (USB convention): a 0 toggles the line, a 1 leaves it. Applied after stuffing on transmit and before destuffing on receive.
- **Differential.** `out` also drives the complement on the next pin (`out_base + 1`), for USB D+/D-.
- The CRC unit sees only data bits, never stuff bits, as CAN and USB require.

Reset the coder at the start of each packet with `set coder, v`.

- **Manchester (IEEE 802.3 convention: 1 = low then high, 0 = high then low).** On transmit, `out pins, 1` drives the first half (the inverted bit) and starts a timer; after LINECTRL `[9:5]` ticks the coder drives the second half by itself while the program goes on. So one `out pins, 1 [n]` per bit is enough, and for 10BASE-T at 60 MHz (clkdiv 1) that is 6 ticks per bit with a half of 3. With differential output on, the next pin gets the complement (TD+/TD-).
  On receive, a hardware decoder watches the `in_base` pin. The mid-bit edge gives the bit (rising = 1, falling = 0); after each edge the decoder ignores the line for LINECTRL `[14:10]` clocks, so the edges between equal bits are skipped. Set the holdoff to about 3/4 of a bit (5 clocks for 10 Mbit/s at 60 MHz). The clock is recovered from every bit, so there is no drift limit on the frame length. `in pins, 1` waits for the next decoded bit. When the line stops toggling for more than twice the holdoff after a frame, the end-of-frame flag (`mov dst, status` bit 1) is set and `in` stops waiting; the next edge clears it again, so stray edges such as a link pulse between frames cannot end the next frame early. `set coder, n` clears the decoder for the next frame.
  `manchester_tx.pe` and `manchester_rx.pe` move raw Manchester bits. `ethernet_tx.pe` and `ethernet_rx.pe` handle whole 10BASE-T frames: the transmitter sends normal link pulses while idle, makes the preamble and SFD itself and appends the FCS from the CRC unit; the receiver skips the preamble, finds the SFD and returns the CRC residue (0xC704DD7B for a good FCS).

- **NRZ clock recovery** (LINECTRL `[15]`, lanes 0 and 1 only, to fit the routing budget; on lanes 2 and 3 the bit and the bus monitor are ignored). For NRZ protocols where firmware cannot count clocks (CAN, full-speed USB), a hardware decoder recovers the bit clock: every edge on the `in_base` pin restarts the bit phase, the pin is sampled `[14:10]` ticks after the edge and then every `[9:5]` ticks while the level holds. The decoder NRZI-decodes and destuffs the samples (stuff errors set status bit 0), so `in pins, 1` waits for the next real data bit and counted loops count data bits only. With `[1]` set it also watches `in_base + 1`: both pins low (USB SE0) sets status bit 1 and makes `in` stop waiting. `set coder` clears it, after which it waits for the next edge, so firmware clears it while the line idles and the frame's first edge starts it. With the bus monitor on (PINCTRL2 `[11]`), every sample is compared with the lane's own `out_base` pin, and a mismatch (lost CAN arbitration, bit error) sets status bit 2. The input synchronizer adds 2 clocks, so the sample point is measured from 2 clocks after the real edge; at 5 clocks per bit (full-speed USB) use 1.

## Host SPI commands

One command per CS_n frame, MSB first. Read data always comes back in bytes 3 and 4 (0-indexed) of the frame. For commands `10` to `7x`, bits `[3:2]` of the command byte select the lane (so `14` writes lane 1's SRAM, `68` reads lane 2's status); the codes below are for lane 0.

| Frame | Effect |
|---|---|
| `10 addr hi lo` | Write an instruction (same as `70`) |
| `20 reg hi lo` | Write config register |
| `30` / `31` / `32` | Run / halt / restart at address 0 (reset PC, registers, pins, FIFOs) |
| `33 addr` | Restart at `addr` |
| `40 hi lo` | Push word into TX FIFO (dropped if full) |
| `50 xx ST HI LO` | Pop RX FIFO. Byte 2 is the lane status from before the pop (bit 2 set = the FIFO was empty and HI LO are 0), so one frame both checks and pops |
| `60 xx xx ST xx` | Status: `[0]` tx empty, `[1]` tx full, `[2]` rx empty, `[3]` rx full, `[4]` running, `[5]` stuff error |
| `70 addr hi lo` | Write SRAM word (core halted) |
| `71 addr xx HI LO` | Read SRAM word (core halted) |
| `80 mask` / `81 mask` / `82 mask` | Run / halt / restart every lane whose bit is set in `mask`, in the same clock cycle |
| `83 m` | Fast port: `m[3]` on, `m[2]` direction (0 push into the TX FIFO, 1 pop from the RX FIFO), `m[1:0]` lane. `83 00` turns it off |
| `84 m` / `85 m` | Set / clear the shared flags whose bits are set in `m` |
| `60 xx xx ST FL` | Byte 4 of a status frame is the 8 shared flags |

## Fast port

The SPI port tops out at clk/8, about 3 us per 16-bit word, which is too slow to feed 10BASE-T (one word per 1.6 us) beyond what the 8-word FIFOs hold. The fast port moves FIFO words 4 bits at a time on spare pins, one direction at a time, for the lane picked with `83`. Every toggle of `ui[7]` moves one nibble, most significant first, and the fourth toggle completes the word. The pins go through a 2-flop synchronizer, so the host keeps each strobe level for at least 3 clocks, sets the nibble at least 1 clock before a toggle and holds it at least 1 clock after.

- **Push:** the host drives the nibble on `ui[6:3]`. `uo[4]` is the lane's TX FIFO full flag: check it before each word, and wait about 8 clocks after a word before checking again.
- **Pop:** `uo[3:0]` shows the next nibble of the RX FIFO head and `uo[4]` is the RX FIFO empty flag. Check it before each word, read a nibble, toggle, and wait about 8 clocks for the next nibble.

`host/protoemu.py` has the RP2350 PIO programs (`FastPortPio`): at a 50 MHz PIO clock a word takes about 0.7 us, so full-size Ethernet frames stream in both directions (one at a time). The tests drive the port with the same timing.

## Assembler

```
python3 tools/peasm.py firmware/uart_tx.pe
```

prints one hex word per line. `tools/peasm.py` also exposes `assemble(text)` for scripts and tests.
