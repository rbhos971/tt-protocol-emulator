![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg)

# Programmable protocol emulator

An open-source ASIC that speaks wire protocols in firmware. Four small cores ("lanes"), each with its own program SRAM, bit-bang protocols on 8 shared GPIO pins. A new protocol is a new program, usually 10 to 40 instructions, not a new chip.

Built for the [Jane Street protocol emulator ASIC competition](https://blog.janestreet.com/protocol-emulator-asic-competition/) on Tiny Tapeout, IHP SG13 CMOS5L (130 nm), 8x4 tiles.

## Highlights

- **30 firmware programs covering 17 protocols, all tested against device models:** UART, SPI and I2C (controller and target), low- and full-speed USB, 10BASE-T Ethernet frames with on-chip FCS, CAN 2.0A with arbitration, SWD, JTAG, PS/2, LIN, DALI, 1-Wire, WS2812, DMX512, NEC infrared, MIDI, and a logic analyzer.
- **Four lanes at once,** each with its own 256-instruction SRAM, FIFOs, CRC unit and line coder. Eight shared flags let lanes start together or hand off work in hardware.
- **A timing-first instruction set.** One instruction per tick, with per-instruction delays and side-set. SPI mode 0 is 2 instructions, UART TX is 8, full-speed USB TX is 13.
- **Generic hardware assists** where firmware can't keep up at 60 MHz: a CRC unit for any polynomial (up to 32 bits) that can append the CRC by itself, USB/CAN bit stuffing, NRZI, Manchester, and NRZ clock recovery on every lane.
- **Protocols it wasn't designed for.** SWD, JTAG, PS/2, LIN and DALI were added after the hardware was finished, as firmware only.
- **Verified three ways:** protocol models written from the specs, a clock-accurate reference model of the core fuzzed against the RTL (it found two real bugs), and mutation testing to prove the tests catch bugs. The full suite also runs on the gate-level netlist.
- **Guaranteed 66 MHz** in the slow corner (72.9 MHz measured). The demo board runs it at 60 MHz.

## Documentation

| Document | Contents |
|---|---|
| [docs/architecture.md](docs/architecture.md) | How the chip is built and why: lanes, the two-stage fetch, hardware assists, host interface, physical design, limitations |
| [docs/isa.md](docs/isa.md) | Instruction set, operand encodings, config registers, CRC unit, line coder, host SPI commands, fast port |
| [docs/writing_firmware.md](docs/writing_firmware.md) | Writing protocols, by example, and the protocols added after the hardware was frozen |
| [docs/verification.md](docs/verification.md) | Verification approach and results, timing closure, and how AI tools were used |
| [docs/info.md](docs/info.md) | Tiny Tapeout datasheet page: how to test, the firmware list, external hardware |
| [host/README.md](host/README.md) | Host driver for the RP2350 (MicroPython) and PC |

## Quick start

```sh
# assemble a program
python3 tools/peasm.py firmware/uart_tx.pe

# run the tests (cocotb + Icarus Verilog)
cd test
make                          # 85 protocol, core and host-driver tests
make -f Makefile.fuzz         # differential fuzzing against the reference model
```

On the demo board, copy `host/protoemu.py` and `host/fw_images.py` to the RP2350 and run `host/examples/demo_board.py`.

## Repository

| Path | Contents |
|---|---|
| `src/` | RTL: `project.v` (top, GPIO mux, shared flags), `pe_core.v` (lane), `host_if.v` (SPI host interface), `fastport.v`, `fifo.v`; flow config and SDCs |
| `firmware/` | Protocol programs (`.pe` assembly) |
| `tools/` | Assembler (`peasm.py`) and image builder |
| `host/` | Host driver and generated firmware images |
| `test/` | cocotb testbenches, protocol models, reference model and fuzzer |

## Status

| | |
|---|---|
| Area | 556,908 um2 (57.7% utilization), 4 IHP SRAM macros |
| Timing | 72.9 / 112.1 / 162.7 MHz (slow / typical / fast), signed off at 66 MHz |
| Checks | GDS, DRC, LVS, precheck and gate-level tests pass in CI |

Licensed under Apache 2.0 (see [LICENSE](LICENSE)).
