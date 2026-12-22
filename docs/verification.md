# Verification

Three questions drove the verification of this chip:

1. **Does each protocol actually work?** Each firmware is tested against an independent model of the other side of the wire, written from the protocol's spec.
2. **Does the core do exactly what the ISA document says, in every clock?** A reference model of a lane, written from [isa.md](isa.md), runs random programs in lockstep with the RTL.
3. **Would the tests notice a bug?** Bugs are deliberately put into the RTL, firmware and models (mutation testing), and every one has to make a test fail.

On top of that, the whole suite runs again on the post-layout gate-level netlist in CI, and every push runs a new random seed of the fuzzer.

| Layer | What | Size |
|---|---|---|
| Protocol tests | Firmware against independent device or bus models (cocotb, Icarus) | 81 tests in [`test/test.py`](../test/test.py) |
| Host driver tests | The real MicroPython/CPython driver, run against the RTL | 4 tests in [`test/test_driver.py`](../test/test_driver.py) |
| Differential fuzzing | Random programs, RTL vs reference model, compared every clock | 24,000 programs x 400 clocks locally; 1,500 more per push in CI |
| Mutation testing | Deliberate bugs in RTL, firmware and models must fail a test | Every new block and firmware |
| Gate-level simulation | The full suite on the routed netlist | Every chip build in CI |
| Lint | Verilator `-Wall` | Clean |
| Physical | DRC, LVS, antenna, STA over 3 corners, Tiny Tapeout precheck | Every chip build |

## 1. Protocol tests

Every firmware file is tested against a model of what it talks to. The models are written from the protocol specs, not from the firmware, and they check timing and error handling, not just the happy path. Most models act on the chip's real pins through the top-level `tt_um` wrapper, the same way the board will.

| Protocol | Model | What the test checks |
|---|---|---|
| UART TX/RX | Bit-level transmitter and receiver | Exact bit times, framing; MIDI at 31,250 baud |
| SPI controller and target | SPI device and controller models | Modes, CS framing, MISO released when CS is high |
| I2C controller | I2C device with clock stretching | Write, read, NACK on a wrong address, 100 kHz bit timing |
| I2C target | A 24C02 EEPROM role, driven by the chip's own I2C controller on another lane | Clock stretching, START/STOP/repeated START, NACK and recovery |
| Low-speed USB | Packet encoder and decoder with NRZI and stuffing | CRC16, handshakes, odd-length packets, bad-CRC detection, at 60 and 48 MHz, two-lane loopback |
| Full-speed USB | Sender with 0.8% clock error and jitter | Clock recovery, destuffing, SE0, CRC residue; on every lane in v7 |
| 10BASE-T | Manchester sender with ±1% clock error; Ethernet frames | Preamble/SFD, FCS (checked against zlib's CRC-32), link pulses, 64-byte frames over the fast port |
| CAN 2.0A | A reference CAN node on a wired-AND bus | Exact bit grid, stuffing, CRC-15, ACK, arbitration won and lost, error frames, 1.5% clock error, long equal-bit runs |
| SWD | ARM ADIv5 debug port | Line reset, IDCODE, power-up handshake, AP access with a WAIT retry, parity both ways |
| JTAG | IEEE 1149.1 TAP state machine | Reset, IDCODE, IR and DR scans, write and read back, BYPASS delay |
| PS/2 | Keyboard that drives the clock | Make and break codes; reset and LED commands with request-to-send and the device's ack |
| LIN | Responder node | Break, sync, protected-ID parity, enhanced and classic checksums, both directions |
| DALI | Control gear on a 6% slow clock | Manchester frames, queries answered, a command with no reply (receive timeout) |
| 1-Wire | DS18B20-style ROM | Reset/presence, read ROM, CRC-8 |
| WS2812, DMX512, NEC IR, logic analyzer | Timing decoders | Bit and slot timing within the spec windows |
| Core features | Directed tests | Computed jumps, wrap, delays, side-set, the pipeline hazards (`!osre` after `out`, after autopull, with a stuff bit due, `x != y` after `set`), CRC read interlock, shared flags, four lanes at once, GPIO priority |

Two habits made these tests stronger.

- **Check the exact timing, not just the data.** The CAN test, for example, checks that every edge the chip drives lands on the 20-tick bit grid. An early version of `can_tx.pe` used 21 ticks per bit and still passed a data-only check, because the model resynchronized. The bit-grid check caught it.
- **Stress the clock relationship.** Receivers are tested against senders with deliberate clock error (0.8% for full-speed USB, 1% for 10BASE-T, 1.5% for CAN, 6% for DALI), not against a sender on the same clock.

## 2. Reference model and differential fuzzing

The protocol tests show that 30 programs work. They cannot show that the core does what the ISA says for programs nobody has written yet, and flexibility is the point of this chip. So there is a second, independent description of the core: a clock-accurate Python model of one lane ([`test/pe_model.py`](../test/pe_model.py), about 280 lines), written from [isa.md](isa.md).

```mermaid
flowchart LR
    gen["Random generator<br/>256-word program, config,<br/>pin stimulus, host FIFO traffic"]
    rtl["RTL lane<br/>tb_fuzz.v"]
    model["Python model<br/>pe_model.py"]
    cmp{"Compare<br/>every clock"}
    gen --> rtl --> cmp
    gen --> model --> cmp
```

- **What is random.** A full 256-word memory of random instructions (weighted toward the interesting ones, with jumps mostly inside the program), random clock divider, pin groups, side-set width, wrap points, shift directions, autopush/autopull thresholds (including out-of-range values), TX FIFO prefill, a pin stimulus with random hold times, and random host pushes and pops during the run.
- **What is compared, every clock:** x, y, ISR, OSR, both shift counters, the output pins, pin directions, both FIFO depths and the shared flags.
- **Scope.** The line coder and CRC feeding are left out, because the protocol tests cover them end to end. Everything else in the ISA is in.
- **Size.** 24,000 programs x 400 clocks locally (9.6 million clocks in lockstep). Every push to GitHub runs 1,500 more with a new seed, so coverage keeps growing.

### What it found

Writing the model was useful on its own. It forced a precise reading of the spec, and turned up about ten behaviours [isa.md](isa.md) never stated: bit counts of 0 or above 16, how pins wrap, when autopush and autopull fire, what a non-blocking push into a full FIFO does, whether `x--` decrements at zero, which of side-set and an instruction's own pin write wins. Those are now in the [operand encodings and exact semantics](isa.md#operand-encodings-and-exact-semantics) section.

Running it found two real RTL issues that the 79 hand-written tests at the time had missed.

1. **A simulation/synthesis mismatch in the fetch logic.** The function that computes the next fetch address read the wrap registers as module-level signals instead of taking them as arguments. In Verilog, a continuous assignment that calls a function is only re-evaluated when the function's arguments change. So in RTL simulation, a newly written wrap bound could be ignored on the first fetch. Synthesis treats those signals as normal inputs, so the chip was always right: RTL simulation disagreed with the hardware. It only shows up when the wrap register changes and no argument does, which is why no directed test hit it.
2. **A real timing inconsistency in `jmp !osre`.** At CLKDIV 1, the jump condition saw a word the host pushed in the previous clock. At CLKDIV 2 or more, the instruction waits in the register, and that path did not see it, so the jump fell through. Firmware that waits on `!osre` while the host feeds it could notice.

Both have regression coverage. A directed test recreates the exact wrap case, and the model encodes the `jmp !osre` rule exactly, so the fuzzer checks it either way.

### Checking the checker

To make sure the fuzzer can see bugs, mutations went into both sides: `jmp pin` sampling the current clock instead of the previous one, the refill bubble after a computed jump removed, `x--` not decrementing, both RTL fixes reverted. Each was caught within 60 clocks.

One lesson: a mutation that "survives" is not always a weak test. The first wrap mutation survived because the generator rarely produced a wrap on the first instruction with an empty TX FIFO. That led to a bias in the generator (10% of cases wrap at address 0) plus the directed test. Another survivor (a JTAG change that moved TCK's rising edge by one tick) turned out to be behaviourally equivalent, and was replaced with a meaningful mutation.

## 3. Mutation testing

Each new block or firmware got the same treatment: break it on purpose in a realistic way, then make sure some test fails. A few examples:

| Mutation | First result | Action |
|---|---|---|
| CAN stuff-run counter not reset | Survived | Added frames with long equal-bit runs; now caught |
| A lane's flags not wired (lane 3) | Survived | Test changed so every lane sets its own flag; now caught |
| Flag-copy mask removed (double consume) | Caught | Added a back-to-back `wait 1 irq` test that observes pins only |
| SWD: missing turnaround clock | Caught | |
| PS/2: request-to-send inhibit too short | Caught | |
| LIN: bit time 20% long | Caught | |
| DALI: half-bit 2 ticks long; receive sample point moved | Caught | |
| Full-speed USB receive path (three mutations in the clock-recovery decoder) | Caught | |

## 4. Gate-level simulation

Every chip build in CI runs the whole test suite on the routed netlist. Gate-level simulation found no design bugs. It did find two tests that peeked at internal registers, which don't exist under those names after synthesis. Those tests now observe the pins, which is also closer to what a user can see.

## Timing closure

The chip has to meet timing in the slow corner (1.08 V, 125 C) with the SRAM macros, the pin synchronizers and the forwarded jump conditions all in the same clock. Getting there took several rounds. Each one taught something about the flow, so they are recorded here.

| Build | Change | Result | Lesson |
|---|---|---|---|
| v5.1 | Single-stage fetch | 55.5 MHz | SRAM clock-to-output in the execute path |
| v5.5 | Two-stage fetch with forwarded jump conditions | 61.0 MHz | Took the SRAM out of the execute path |
| v5.8 | 32-bit CRC, any number of bits per instruction | Failed: synthesis grew to 847k um2 | Timing-driven buffering cliff; limited the CRC to 8 bits per instruction |
| v5.9 | | 62.8 MHz | |
| v6, first try | Clock recovery on all lanes | Failed: routing congestion after 4 hours, 370 DRC errors | Area 569k at a 60% placement density target |
| v6, trim | Clock recovery on lanes 0 and 1 only | Failed by 0.17 ns | One shared-flags register drove all lanes through a weak buffer |
| v6, per-lane flag copies | Each lane registers the flags | Failed by 0.56 ns | Synthesis merged the four identical copies back into one |
| v6 | Copies made distinct (each masks its own clear) | **71.6 MHz** | |
| v6.1 | One-signal fix for `jmp !osre` | Failed: 7,422 routing overflows | 6k um2 more tipped a design sitting at the routing limit |
| v6.3 candidate | Wrap fix as an argument refactor, `!osre` fix reverted | Failed: 56.4 MHz | Logically identical RTL, very different netlist |
| v6.3 | Byte-identical v6 netlist, simulation-only wrap fix | **71.6 MHz** (exactly v6) | See below |
| v7, A | Max-slew limit and resizer setup margins (config only) | **77.2 MHz** | The SDCs never set a max transition |
| v7, D | Same config on the 56.4 MHz netlist | 56.0 MHz | The remaining issue is a structurally deep path |
| v7 | Clock recovery on all lanes, CRC-32 on lanes 0 and 1, signoff at 66 MHz | **72.9 MHz**, passes 66 MHz | |

Three things from this are worth calling out.

**The flow is deterministic, so small RTL changes are experiments.** Rebuilding v6's exact `pe_core.v` on a later tree reproduced v6's results to the last digit (71.6303 MHz, 562,950.6 um2). So when logically equivalent RTL gave 56 MHz instead of 72, the netlist was the cause, not noise. The slow path runs from a heavily fanned-out register, through the mux tree that computes the forwarded jump condition, to the next-fetch logic and the SRAM address. How well synthesis builds that tree decides the result.

**A simulation-only fix that synthesis cannot see.** The wrap simulation mismatch (above) needed an RTL change, but any RTL change re-rolled timing. The fix keeps v6's exact tokens on v6's exact lines for synthesis, and gives the simulator a different function call:

```verilog
wire [7:0] fa_adv = `ifdef SYNTHESIS succ( `else succ_w(wrap_top, wrap_bot, `endif ...);
```

`succ_w`, which takes the wrap bounds as arguments, sits in an `` `ifndef SYNTHESIS `` block after the rest of the module. Yosys defines `SYNTHESIS` by default, and its output for the new file was checked to be identical to v6's in names and structure. The only differences were source-location attributes. The rebuild reproduced v6's timing exactly, and the directed test and the fuzzer pass in simulation.

**A missing constraint hid as "bad luck".** Our implementation and signoff SDCs only apply `set_max_transition` when `MAX_TRANSITION_CONSTRAINT` is set, and it never was. Small gates were left driving long wires at 2.5 ns slew, costing about 5.5 ns on the critical path. Setting a 1.0 ns limit (plus setup margins for the resizer) raised v6.3 from 71.6 to 77.2 MHz with no area change. It did not rescue the badly synthesized netlist (still 56 MHz), which confirmed that the remaining risk is the depth of the forwarded-condition path.

The last round ran four builds in parallel (A, B, C, D), each answering one question, so a failure could be blamed on a single change. That is how v7 came together in one two-hour round.

## Reproducing

```sh
cd test
make                      # 85 RTL tests (protocol, core, host driver)
make -f Makefile.fuzz     # differential fuzzing: FUZZ_N=3000 FUZZ_SEED=7 FUZZ_CYCLES=400
make GATES=yes            # gate-level, after copying the hardened netlist (see test/README.md)
```

A fuzzer failure prints the seed, the case number, the first field that diverged, and the program around both program counters. `FUZZ_ONLY=<case>` replays one case with a clock-by-clock trace.

## Use of AI tools

This project was built with heavy use of an AI coding agent (Anthropic's Claude), as the competition allows when it is described.

- **Who did what.** I set the direction, priorities and scope: which protocols and features, when to take risks with the chip, and when to freeze it. I reviewed results and pushed every version. The agent wrote most of the RTL, firmware, assembler, host driver, tests and models, ran the simulations, started and read the chip builds, and diagnosed failures from the logs.
- **How the risk of AI-written code was handled.** The verification above is designed not to trust any single author, human or AI. The reference model was written from the ISA document, not from the RTL. Protocol models were written from the specs, not from the firmware. Mutation testing checked that the tests catch realistic bugs. Gate-level simulation and the physical checks run on every build. Where the agent made mistakes (a wrong test expectation, a test edit that deleted a block of tests, a model that slept through a host request), the tests or the chip builds exposed them, and the fixes are in the history.
- **What worked well.** Parallel, single-question experiments on the chip flow; fast iteration on firmware against protocol models; writing a second, independent description of the ISA and fuzzing one against the other.
