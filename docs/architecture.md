# Architecture

This chip is a general-purpose protocol emulator: instead of fixed UART, SPI or I2C blocks, it has four small programmable cores ("lanes") that bit-bang protocols from firmware. A protocol is a program of typically 10 to 40 instructions. The hardware adds only the help that firmware cannot do fast enough at 60 MHz (CRCs, bit stuffing, NRZI, Manchester, clock recovery), and keeps that help generic, so it works for protocols the chip was not designed for.

The instruction-level reference is [isa.md](isa.md). This page explains how the pieces fit and why they are built this way.

## Top level

```mermaid
flowchart LR
    host["Host MCU<br/>(RP2350 on the demo board)"]
    subgraph chip["tt_um_rbhos971_protoemu (8x4 tiles, IHP SG13 CMOS5L)"]
        hif["Host interface<br/>SPI target, lane select,<br/>mask run/halt/restart"]
        fp["Fast port<br/>4-bit nibbles"]
        flags["8 shared flags"]
        subgraph lanes["4 lanes"]
            l0["Lane 0"]
            l1["Lane 1"]
            l2["Lane 2"]
            l3["Lane 3"]
        end
        mux["GPIO mux<br/>lowest lane with<br/>output enabled wins"]
        sync["2-flop input<br/>synchronizer"]
    end
    gpio["8 GPIO pins<br/>uio[7:0]"]
    host -- "SPI: ui[2:0], uo[7]" --> hif
    host -- "ui[7:3], uo[4:0]" --> fp
    hif --> lanes
    fp --> lanes
    flags <--> lanes
    hif <--> flags
    lanes --> mux --> gpio
    gpio --> sync --> lanes
```

- **Four lanes** run independently, so UART, SPI, I2C and CAN can all run at once, on any of the 8 GPIO pins. Every lane sees every pin. On output, the lowest-numbered lane with that pin's direction set wins, so lanes can share a bus.
- **The host interface** is an SPI target. The host loads programs into a lane's SRAM, writes its configuration registers, starts and stops it, and moves data through its FIFOs. Mask commands start, stop or restart any set of lanes in the same clock.
- **The fast port** moves FIFO words 4 bits at a time on spare pins, more than 10 times faster than SPI, for protocols whose data rate is higher than the host SPI link (10BASE-T).
- **Eight shared flags** let lanes coordinate. A lane can set, clear or wait on a flag, and so can the host. This allows multi-lane protocols, synchronized starts and token hand-offs.

## A lane

```mermaid
flowchart LR
    sram["Program SRAM<br/>256 x 16 (IHP macro)"]
    ir["Instruction<br/>register"]
    fetch["Next-fetch logic<br/>fall-through, wrap,<br/>jump (forwarded condition)"]
    exec["Execute<br/>x, y, ISR, OSR,<br/>shift counters, delay"]
    div["Clock divider<br/>tick every CLKDIV clocks"]
    txf["TX FIFO<br/>8 x 16"]
    rxf["RX FIFO<br/>8 x 16"]
    crc["CRC unit<br/>any poly, up to 32 bits"]
    lc["Line coder<br/>NRZI, stuffing, Manchester,<br/>clock recovery, differential"]
    pins["Pins"]
    sram --> ir --> exec
    exec --> fetch --> sram
    div --> exec
    txf --> exec --> rxf
    exec <--> crc
    exec <--> lc <--> pins
```

Each lane is a small core with an instruction set built for timing, not computation. It is close in spirit to the RP2040's PIO, extended with hardware for line-coded protocols.

- **One instruction per tick, always.** A tick is every CLKDIV clocks (16-bit divider). Every instruction, taken jumps included, takes exactly one tick plus its optional delay (0 to 31 ticks). Firmware therefore has exact cycle timing, which is what bit-banging needs.
- **Side-set.** Up to two pins can change in the same tick as any instruction, for free. A clock line (SPI SCK, SWCLK, TCK) or a WS2812 data line costs no extra instructions.
- **Two shift registers with counters.** `in` shifts pins (or registers) into the ISR, and `out` shifts the OSR to pins (or registers). Both can fill and drain the FIFOs by themselves (autopush and autopull at a programmable bit count), so a loop like SPI is just two instructions.
- **Program SRAM per lane.** Each lane runs from its own 256 x 16 IHP SRAM macro. Several programs can live in one SRAM, and the host can start any of them by address without reloading.
- **Jump tables.** `out pc, 8` jumps to an address taken from the data stream. Firmware like SWD, 1-Wire and LIN uses this to let the host call "handlers" (send a request, read data, raw bits) with one FIFO word.
- **Status in firmware.** `mov dst, status` reads the line coder's error flags (stuff error, end of frame or packet, bus monitor mismatch) so firmware can report errors.

### Two-stage fetch

The SRAM has a long clock-to-output time. Reading the next instruction in the same clock that the current one executes would put the SRAM in the critical path. So the lane has a two-stage fetch:

1. The instruction that executes comes from a register (`ir`).
2. In the same clock, the SRAM reads the instruction after it. The fetch address is the fall-through address, the wrap address, or the jump target.

To keep "one tick per instruction" for conditional jumps, the jump condition for the instruction being fetched is computed from the state after the current instruction (forwarded x, y, OSR count, FIFO state). Two documented exceptions follow from this:
- A computed jump (`out pc`, `mov pc`) costs one extra clock at CLKDIV 1, since the target only exists after the instruction executes.
- `jmp pin` and `jmp !osre` are decided one clock before the jump executes.

The [verification write-up](verification.md) describes how this pipeline was checked clock by clock against a reference model, and how its timing shaped the physical design.

## Hardware assists

The rule for adding hardware was: only where firmware cannot keep up at 60 MHz, and only in a form that is not tied to one protocol.

| Assist | What it does | Used by |
|---|---|---|
| CRC unit | Any polynomial up to 32 bits (lanes 0 and 1) or 16 bits (lanes 2 and 3). Updates on the bits `out` or `in` shift, up to 8 per instruction. It skips stuff bits, and can **append** the CRC by itself when the TX FIFO runs dry. | USB CRC5/16, CAN CRC-15, Ethernet FCS (CRC-32), 1-Wire CRC-8, any custom CRC |
| Bit stuffing | USB mode (a 0 after six 1s) and CAN mode (opposite bit after five equal bits). Transmit inserts, receive removes, and errors are flagged. | USB, CAN |
| NRZI | USB convention, applied after stuffing on transmit and before destuffing on receive | USB |
| Differential output | The coded bit and its complement on neighbouring pins | USB D+/D-, 10BASE-T TD+/TD- |
| Manchester | Transmit drives the second half-bit by itself. Receive recovers the clock from every mid-bit edge. | 10BASE-T |
| NRZ clock recovery | Every edge restarts the bit phase, the pin is sampled at a programmable point, then decoded, destuffed and checked | CAN, full-speed USB |
| SE0 detection | Ends a USB packet on the D+/D- single-ended zero | USB |
| Bus monitor | Flags when the bus differs from what the lane drives | CAN arbitration |

Everything else is firmware. For example, the CAN controller's arbitration, ACK slot and error checks, I2C clock stretching, the PS/2 request-to-send sequence, DALI's Manchester decoding and the SWD turnarounds are all instructions.

## Host interface and fast port

The host talks to the chip over SPI (mode 0, SCK up to clk/8). One frame is one command: write SRAM, write a config register, run, halt, restart (optionally at an address), push to the TX FIFO, pop the RX FIFO (with status in the same frame), read status and flags. Bits 3:2 of the command pick the lane. The full command list is in [isa.md](isa.md#host-spi-commands).

At clk/8, SPI moves a 16-bit word in about 3 us. That is fine for most protocols (the FIFOs absorb bursts), but 10BASE-T needs a word every 1.6 us for a whole frame. The fast port streams FIFO words 4 bits per strobe on spare pins. The RP2350's PIO drives it at about 0.7 us per word, so full-size Ethernet frames stream in either direction.

The host driver [`host/protoemu.py`](../host/protoemu.py) runs on the RP2350 under MicroPython and on a PC under CPython. The same file is tested against the RTL in simulation.

## Physical design (v7)

| | |
|---|---|
| Process | IHP SG13 CMOS5L (130 nm), Tiny Tapeout, 8x4 tiles |
| Macros | 4 x RM_IHPSG13_1P_256x16_c2_bm_bist (one program SRAM per lane) |
| Synthesized area | 556,908 um2, 57.7% utilization |
| Guaranteed clock | 66 MHz (signoff SDC at 15.15 ns, slow corner) |
| Fmax by corner | 72.9 MHz slow (1.08 V, 125 C), 112.1 MHz typical, 162.7 MHz fast |
| Checks | DRC, LVS, antenna, Tiny Tapeout precheck, gate-level simulation of the full test suite |

The demo board's clock is 60 MHz, and all firmware timings in this repo assume 60 MHz. The 66 MHz signoff gives margin, and matches Tiny Tapeout's estimate of the I/O limit (about 66 MHz output toggling).

Timing closure took several rounds and taught us a lot about this flow. The [verification write-up](verification.md#timing-closure) covers it.

## Design decisions

- **A timing-first ISA instead of a small CPU.** A general CPU would need interrupts or careful cycle counting to hit protocol timing. With one instruction per tick plus delay and side-set, timing is a property of the program text: `out pins, 1 [6]` followed by `jmp` is exactly 8 ticks per bit. Programs stay small (the median here is about 20 instructions), so 256 words per lane is plenty and several programs fit at once.
- **Generic assists, not protocol blocks.** The CRC unit takes any polynomial, and the stuffing modes cover the two schemes in common use. That is how 1-Wire's CRC-8, CAN's CRC-15 and Ethernet's CRC-32 all run on the same hardware, and how protocols can be added that the chip was not built for.
- **Four lanes, each with its own SRAM.** Concurrency was a stated plus in the competition. Real systems also need it: an I2C sensor, a CAN bus and a debug probe at the same time. The SRAM macros are far denser than flip-flop memory, which left room for four full lanes in 8x4 tiles.
- **Device roles too.** Because lanes can follow an external clock (`wait pin`, clock recovery) as easily as they generate one, the same chip can be an I2C or SPI target (an emulated EEPROM, for example), not just a controller.
- **CRC-32 on two lanes, clock recovery on all four.** In v7, clock recovery moved to every lane (so CAN and full-speed USB run on any lane). To pay for it, the 32-bit CRC was limited to lanes 0 and 1, which saves 268 cells per lane. Ethernet is the only protocol here that needs CRC-32, and it already runs on lanes 0 and 1.

## Limitations

- **Pins.** Eight shared GPIO pins. USB, 10BASE-T, CAN and LIN need external transceivers or level shifting, since the chip has no analog pads.
- **Speed.** At 60 MHz, the fastest wire protocols here are full-speed USB (5 clocks per bit) and 10BASE-T (6 clocks per bit). 100BASE-T or high-speed USB are far out of reach.
- **Stacks live on the host.** The lanes move packets and frames. USB enumeration, TCP/IP or a CANopen stack would run on the host.
- **Data rate through the host.** SPI moves a word in about 3 us. Faster streams need the fast port, which is one direction at a time.
- **Small timing rules.** Computed jumps cost a clock at CLKDIV 1. `jmp pin` and `jmp !osre` are decided a clock early. A flag set by one lane is seen by another 2 clocks later. SWD needs SWCLK at or below clk/12, so the target has time to drive SWDIO through the input synchronizer. All of these are in [isa.md](isa.md) and checked by the reference model.
